/**
 * Typed calls for the connected-sources admin route.
 *
 * Every request goes through `requestJson`, which sends the session cookie and
 * echoes the `csrftoken` cookie as `X-CSRFToken` on mutating methods, so this
 * module never handles CSRF itself. A source token is written once and never
 * read back: the responses carry no token field, and the form clears its copy on
 * success.
 */
import { requestJson } from '@/data/apiClient';

import {
  parseConnection,
  parseConnectionListEnvelope,
  parseDreamingSettings,
  type DreamingSettings,
  type SourceConnection,
  type SourceList,
  type SourceProvider,
} from './sourceContracts';

/**
 * Cache keys are scoped by tenant, actor and role. Two tenants, or two roles in
 * one tenant, must never share a source list: the route is admin-only, and the
 * role in the key makes an authorization change miss the old entry instead of
 * serving it.
 */
export function sourceScopeKey(fields: {
  organizationId?: string | null;
  userId?: string | null;
  role?: string | null;
}): string | null {
  const { organizationId, userId, role } = fields;
  if (!organizationId || !userId || !role) return null;
  return `${organizationId}:${userId}:${role}`;
}

export const sourcesQueryKey = (scope: string | null) => ['sources', scope] as const;
export const dreamingSettingsQueryKey = (scope: string | null) =>
  ['dreaming-settings', scope] as const;

export async function fetchSourceConnections(): Promise<SourceList> {
  return parseConnectionListEnvelope(await requestJson<unknown>('/sources/'));
}

export async function createSourceConnection(input: {
  provider: SourceProvider;
  locator: string;
  label: string;
  /** Write-only: sent once, stored encrypted, never returned. */
  token: string;
  /** The explicit consent the form's checkbox records. */
  share_with_workspace: true;
  /**
   * The separate model-assistance opt-in. Sent as a real boolean every time, so
   * the server stores `false` rather than inferring consent from an absent field.
   */
  model_assisted: boolean;
}): Promise<SourceConnection> {
  return parseConnection(
    await requestJson<unknown>('/sources/', {
      method: 'POST',
      body: JSON.stringify(input),
    })
  );
}

export async function updateSourceConnection(
  id: string,
  patch: { enabled: boolean } | { token: string } | { model_assisted: boolean }
): Promise<SourceConnection> {
  return parseConnection(
    await requestJson<unknown>(`/sources/${encodeURIComponent(id)}/`, {
      method: 'PATCH',
      body: JSON.stringify(patch),
    })
  );
}

/**
 * One sync call reads one page and stores the cursor as a checkpoint, including
 * after the final page. A `partial` answer means the run stopped before the
 * source was exhausted, so calling again continues from that checkpoint rather
 * than starting over.
 */
export async function syncSourceConnection(id: string): Promise<SourceConnection> {
  return parseConnection(
    await requestJson<unknown>(`/sources/${encodeURIComponent(id)}/sync/`, {
      method: 'POST',
      body: JSON.stringify({}),
    })
  );
}

export async function fetchDreamingSettings(): Promise<DreamingSettings> {
  return parseDreamingSettings(
    await requestJson<unknown>('/organization-knowledge/brain/dreaming/settings/')
  );
}

export async function updateDreamingSettings(enabled: boolean): Promise<DreamingSettings> {
  return parseDreamingSettings(
    await requestJson<unknown>('/organization-knowledge/brain/dreaming/settings/', {
      method: 'PATCH',
      body: JSON.stringify({ enabled }),
    })
  );
}
