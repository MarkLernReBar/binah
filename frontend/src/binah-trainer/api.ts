/**
 * The trainer's HTTP calls. Every one is same-origin and cookie-authenticated.
 *
 * ``@/data/apiClient.requestJson`` is the single fetch home for this build: it
 * sends ``credentials: 'include'``, refuses an absolute URL (a cross-origin
 * cookie leak), and echoes Django's ``csrftoken`` as ``X-CSRFToken`` on every
 * unsafe method. That is the whole session + CSRF contract, so this module has
 * no authentication code of its own — re-deriving it here is how two clients
 * drift apart and one of them stops sending the token.
 */

import { ApiClientError, requestJson } from '@/data/apiClient';
import {
  mapTrainerAuditTrail,
  mapTrainerProfileOptions,
  mapTrainerRecenterRuns,
  mapTrainerSessionDetail,
  mapTrainerSessionsOverview,
  type TrainerAuditEventView,
  type TrainerProfileOptionView,
  type TrainerRunView,
  type TrainerSessionDetailView,
  type TrainerSessionsOverviewView,
} from './adapters';
import type {
  TrainerApplyResponse,
  TrainerAuditTrailResponse,
  TrainerComparisonImportRequest,
  TrainerCreateProfileRequest,
  TrainerCreateSessionRequest,
  TrainerPickRequest,
  TrainerPickResponse,
  TrainerProfileOptionPayload,
  TrainerRecenterResponse,
  TrainerRecenterRunsResponse,
  TrainerReviewResponse,
  TrainerSessionDetailResponse,
  TrainerSessionListResponse,
  TrainerSessionWorkflowResponse,
} from './contracts';

/**
 * Base path, RELATIVE TO ``requestJson``'s ``/api/v1`` prefix.
 *
 * The shared client prepends ``/api/v1``, so this is ``/api/v1/trainer`` on the
 * wire — the mount in ``binah/urls.py``. Writing the full path here would produce
 * ``/api/v1/api/v1/trainer`` and a 404 that reads like a missing session.
 */
export const TRAINER_API_BASE = '/trainer';

/** Context profiles live on their own mount, not under the trainer. */
export const CONTEXT_PROFILES_PATH = '/context-profiles/';

export const TRAINER_ROUTES = {
  recenterRuns: `${TRAINER_API_BASE}/recenter-runs/`,
  auditTrail: `${TRAINER_API_BASE}/audit-trail/`,
  sessions: `${TRAINER_API_BASE}/sessions/`,
  createSession: `${TRAINER_API_BASE}/sessions/create/`,
  session: (sessionId: string) => `${TRAINER_API_BASE}/sessions/${sessionId}/`,
  importComparisons: (sessionId: string) =>
    `${TRAINER_API_BASE}/sessions/${sessionId}/comparisons/`,
  prescreen: (sessionId: string) => `${TRAINER_API_BASE}/sessions/${sessionId}/prescreen/`,
  approve: (sessionId: string) => `${TRAINER_API_BASE}/sessions/${sessionId}/approve/`,
  pick: (sessionId: string, comparisonId: string) =>
    `${TRAINER_API_BASE}/sessions/${sessionId}/comparisons/${comparisonId}/pick/`,
  apply: (sessionId: string) => `${TRAINER_API_BASE}/sessions/${sessionId}/apply/`,
  recenter: (sessionId: string) => `${TRAINER_API_BASE}/sessions/${sessionId}/recenter/`,
  review: (sessionId: string) => `${TRAINER_API_BASE}/sessions/${sessionId}/review/`,
  contextProfiles: CONTEXT_PROFILES_PATH,
} as const;

export async function fetchTrainerRecenterRuns(): Promise<TrainerRunView[]> {
  const response = await requestJson<TrainerRecenterRunsResponse>(TRAINER_ROUTES.recenterRuns);
  return mapTrainerRecenterRuns(response);
}

export async function fetchTrainerAuditTrail(): Promise<TrainerAuditEventView[]> {
  const response = await requestJson<TrainerAuditTrailResponse>(TRAINER_ROUTES.auditTrail);
  return mapTrainerAuditTrail(response);
}

export async function fetchTrainerSessions(): Promise<TrainerSessionsOverviewView> {
  const response = await requestJson<TrainerSessionListResponse>(TRAINER_ROUTES.sessions);
  return mapTrainerSessionsOverview(response);
}

/**
 * The context profiles an administrator may calibrate against.
 *
 * An empty array is a legitimate answer and the screen has to handle it: a
 * freshly bootstrapped workspace with no profile cannot create a session, and
 * saying "choose a profile" over an empty list would be a dead end.
 */
export async function fetchTrainerProfiles(): Promise<TrainerProfileOptionView[]> {
  const response = await requestJson<
    TrainerProfileOptionPayload[] | { results?: TrainerProfileOptionPayload[] }
  >(CONTEXT_PROFILES_PATH);
  return mapTrainerProfileOptions(response);
}

export async function createContextProfile(
  body: TrainerCreateProfileRequest
): Promise<TrainerProfileOptionPayload> {
  return requestJson<TrainerProfileOptionPayload>(CONTEXT_PROFILES_PATH, {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

export async function createTrainerSession(
  body: TrainerCreateSessionRequest
): Promise<TrainerSessionWorkflowResponse> {
  return requestJson<TrainerSessionWorkflowResponse>(TRAINER_ROUTES.createSession, {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

/**
 * Import authentic pairs. No score is sent, because none is accepted: the server
 * refuses a body carrying one rather than dropping it.
 */
export async function importTrainerComparisons(
  sessionId: string,
  body: TrainerComparisonImportRequest
): Promise<TrainerSessionWorkflowResponse> {
  return requestJson<TrainerSessionWorkflowResponse>(
    TRAINER_ROUTES.importComparisons(sessionId),
    { method: 'POST', body: JSON.stringify(body) }
  );
}

/** Score the session's pairs with THIS workspace's configured model. */
export async function prescreenTrainerSession(
  sessionId: string
): Promise<TrainerSessionWorkflowResponse> {
  return requestJson<TrainerSessionWorkflowResponse>(TRAINER_ROUTES.prescreen(sessionId), {
    method: 'POST',
    body: JSON.stringify({}),
  });
}

/** The operator's explicit sign-off: nothing can be decided before it. */
export async function approveTrainerSession(
  sessionId: string
): Promise<TrainerSessionWorkflowResponse> {
  return requestJson<TrainerSessionWorkflowResponse>(TRAINER_ROUTES.approve(sessionId), {
    method: 'POST',
    body: JSON.stringify({}),
  });
}

export async function fetchTrainerSessionDetail(
  sessionId: string
): Promise<TrainerSessionDetailView> {
  const response = await requestJson<TrainerSessionDetailResponse>(
    TRAINER_ROUTES.session(sessionId)
  );
  return mapTrainerSessionDetail(response);
}

export async function pickTrainerComparison(
  sessionId: string,
  comparisonId: string,
  body: TrainerPickRequest
): Promise<TrainerPickResponse> {
  return requestJson<TrainerPickResponse>(TRAINER_ROUTES.pick(sessionId, comparisonId), {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

export async function applyTrainerSession(sessionId: string): Promise<TrainerApplyResponse> {
  return requestJson<TrainerApplyResponse>(TRAINER_ROUTES.apply(sessionId), { method: 'POST' });
}

export async function recenterTrainerSession(sessionId: string): Promise<TrainerRecenterResponse> {
  return requestJson<TrainerRecenterResponse>(TRAINER_ROUTES.recenter(sessionId), {
    method: 'POST',
  });
}

export async function reviewTrainerSession(
  sessionId: string,
  decision: 'accepted' | 'rejected',
  note = ''
): Promise<TrainerReviewResponse> {
  return requestJson<TrainerReviewResponse>(TRAINER_ROUTES.review(sessionId), {
    method: 'POST',
    body: JSON.stringify({ decision, note }),
  });
}

/**
 * The machine reason a trainer write was refused, or null.
 *
 * Every trainer refusal is a 4xx with a structured body: ``{"applied": false,
 * "reason": "comparisons_pending"}``, ``{"created": false, "reason":
 * "source_session_not_applied"}``, ``{"error": "trainer_session_not_operator_approved"}``.
 * ``requestJson`` throws on 4xx (correctly), so the reason rides on the error
 * payload — and showing it verbatim is the difference between an operator who
 * knows what to do next and one who reads "the request was refused".
 */
export function trainerRefusalReason(error: unknown): string | null {
  if (!(error instanceof ApiClientError)) {
    return null;
  }
  const payload = error.payload;
  if (payload === null || typeof payload !== 'object') {
    return null;
  }
  const record = payload as { reason?: unknown; error?: unknown; detail?: unknown };
  for (const candidate of [record.reason, record.error, record.detail]) {
    if (typeof candidate === 'string' && candidate.trim()) {
      return candidate.trim();
    }
  }
  return null;
}
