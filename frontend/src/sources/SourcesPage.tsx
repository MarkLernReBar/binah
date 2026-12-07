/**
 * Connected sources — the administrator's surface for what Binah reads outside
 * the workspace.
 *
 * Three things this page refuses to do:
 *
 * 1. Call a saved connection a successful sync. Creating a connection answers
 *    "saved, not yet read"; only a sync response can say queued, running,
 *    partial, succeeded or failed, and each one has its own sentence.
 * 2. Treat a partial sync as finished. It offers "Continue sync", which resumes
 *    from the cursor checkpoint the backend stored.
 * 3. Offer the form to a member who cannot use it. The backend requires a live
 *    workspace administrator on every source route; this page reads the same
 *    role and renders an explanation instead of controls, and it does not read
 *    the list at all.
 *
 * The source token is write-only: it is posted once and the form clears it on
 * success. Nothing on this page reads a token back.
 */
import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { readThrownErrorMessage } from '@/data/httpErrors';
import { useSession } from '@/data/useSession';
import {
  Banner,
  Button,
  Card,
  Checkbox,
  EmptyState,
  FormField,
  Input,
  Pill,
  Toggle,
} from '@/design-system';
import { isAdminRole } from '@/features/knowledge/brain/useWaitingBrainPages';
import { formatInstant } from '@/lib/time/formatInstant';

import {
  MODEL_ASSIST_FALLBACK,
  PROVIDER_GUIDES,
  SOURCE_PROVIDER_IDS,
  modelStateLabel,
  providerGuide,
  syncState,
  utcHourLabel,
  type ProviderGuide,
  type SourceConnection,
  type SourceList,
  type SourceProvider,
} from './sourceContracts';
import {
  createSourceConnection,
  dreamingSettingsQueryKey,
  fetchDreamingSettings,
  fetchSourceConnections,
  sourceScopeKey,
  sourcesQueryKey,
  syncSourceConnection,
  updateDreamingSettings,
  updateSourceConnection,
} from './sourcesApi';
import { DREAMING_REPORT_PATH, REVIEW_QUEUE_PATH } from './sourcesRoutes';
import './SourcesPage.css';

type NoticeTone = 'info' | 'danger';
type Notice = { tone: NoticeTone; message: string };

export function SourcesPage() {
  const session = useSession();
  const view = session.data?.authenticated ? session.data : null;
  const canManage = isAdminRole(view?.role);
  const scope = view
    ? sourceScopeKey({
        organizationId: view.organization.id,
        userId: view.user_id,
        role: view.role,
      })
    : null;

  return (
    <section className="sources-page" aria-labelledby="sources-title" data-testid="sources-page">
      <header className="sources-page__header">
        <p className="sources-overline">Connected sources</p>
        <h1 id="sources-title" className="rb-type-title">
          Sources
        </h1>
        <p className="rb-type-body-sm sources-muted">
          Binah reads the material you connect here and proposes what it finds. A proposal changes
          nothing until a reviewer accepts it.
        </p>
      </header>
      {canManage ? (
        <>
          <DreamingCard scope={scope} />
          <CreateConnectionCard scope={scope} />
          <ConnectionList scope={scope} />
        </>
      ) : (
        <AdminOnlyNotice />
      )}
    </section>
  );
}

function AdminOnlyNotice() {
  return (
    <Card>
      <div data-testid="sources-admin-only">
        <h2 className="rb-type-title-sm">Administrators only</h2>
        <p className="rb-type-body-sm sources-muted">
          Connecting a source shares selected material with the whole workspace, so only a
          workspace administrator can create, pause or sync a connection. Ask an administrator if a
          source needs to be connected.
        </p>
      </div>
    </Card>
  );
}

function DreamingCard({ scope }: { scope: string | null }) {
  const queryClient = useQueryClient();
  const queryKey = dreamingSettingsQueryKey(scope);
  const settings = useQuery({
    queryKey,
    queryFn: fetchDreamingSettings,
    enabled: Boolean(scope),
    retry: false,
  });
  const [saveError, setSaveError] = useState<string | null>(null);
  const save = useMutation({
    mutationFn: (enabled: boolean) => updateDreamingSettings(enabled),
    onSuccess: saved => {
      setSaveError(null);
      queryClient.setQueryData(queryKey, saved);
    },
    onError: error => {
      setSaveError(readThrownErrorMessage(error, 'The nightly setting was not saved.'));
    },
  });

  return (
    <Card>
      <div className="sources-card__head">
        <div>
          <h2 className="rb-type-title-sm">Nightly run</h2>
          <p className="rb-type-body-sm sources-muted">
            Overnight, Binah reviews what it has read and proposes changes. Every proposal still
            waits for a person.
          </p>
        </div>
        <a className="sources-link" href={DREAMING_REPORT_PATH}>
          Open the dreaming report
        </a>
      </div>
      {settings.isPending ? (
        <p className="rb-type-body-sm sources-muted" role="status">
          Reading the nightly setting…
        </p>
      ) : settings.isError ? (
        <div className="sources-inline-error" role="alert">
          <p className="rb-type-body-sm">
            The nightly setting could not be read:{' '}
            {readThrownErrorMessage(settings.error, 'the server did not answer.')}
          </p>
          <Button
            label="Try again"
            variant="ghost"
            size="sm"
            onClick={() => void settings.refetch()}
          />
        </div>
      ) : (
        <div className="sources-nightly">
          <Toggle
            on={settings.data.enabled}
            onToggle={() => save.mutate(!settings.data.enabled)}
            disabled={save.isPending}
            label={`Nightly run at ${utcHourLabel(settings.data.utc_hour)}`}
          />
          <p className="rb-type-body-sm sources-muted" data-testid="sources-nightly-state">
            {settings.data.enabled
              ? `On. The run starts every night at ${utcHourLabel(settings.data.utc_hour)}.`
              : 'Off. Nothing runs overnight until you turn it on.'}
          </p>
        </div>
      )}
      {saveError ? (
        <p className="rb-type-body-sm sources-error" role="alert">
          {saveError}
        </p>
      ) : null}
    </Card>
  );
}

function CreateConnectionCard({ scope }: { scope: string | null }) {
  const queryClient = useQueryClient();
  const [provider, setProvider] = useState<SourceProvider>('slack');
  const [label, setLabel] = useState('');
  const [locator, setLocator] = useState('');
  const [token, setToken] = useState('');
  const [acknowledged, setAcknowledged] = useState(false);
  const [modelAssisted, setModelAssisted] = useState(false);
  const [saved, setSaved] = useState<SourceConnection | null>(null);
  const guide = PROVIDER_GUIDES[provider];
  const consent = useModelAssistConsent(scope);

  const create = useMutation({
    mutationFn: () =>
      createSourceConnection({
        provider,
        locator: locator.trim(),
        label: label.trim(),
        token: token.trim(),
        share_with_workspace: true,
        model_assisted: modelAssisted,
      }),
    onSuccess: connection => {
      setSaved(connection);
      // The token was written once; the form must not keep a copy of it.
      setLabel('');
      setLocator('');
      setToken('');
      setAcknowledged(false);
      setModelAssisted(false);
      queryClient.setQueryData<SourceList>(sourcesQueryKey(scope), current => {
        const rows = current?.connections ?? [];
        return {
          connections: [...rows.filter(row => row.id !== connection.id), connection],
          modelAssistConsent: current?.modelAssistConsent ?? '',
        };
      });
      // The list is the server's answer, not this form's guess.
      void queryClient.invalidateQueries({ queryKey: sourcesQueryKey(scope) });
    },
    onError: () => setSaved(null),
  });

  const canSubmit = Boolean(
    label.trim() &&
      locator.trim() &&
      acknowledged &&
      (!guide.tokenRequired || token.trim()) &&
      !create.isPending
  );

  function chooseProvider(next: SourceProvider) {
    setProvider(next);
    // A locator and token belong to one provider's shape; neither carries over.
    setLocator('');
    setToken('');
    setSaved(null);
    create.reset();
  }

  return (
    <Card>
      <div className="sources-card__head">
        <div>
          <h2 className="rb-type-title-sm">Connect a source</h2>
          <p className="rb-type-body-sm sources-muted">
            Choose one provider, one place inside it, and confirm that selected material may be
            shared with this workspace.
          </p>
        </div>
      </div>
      {saved ? (
        <div role="status" className="sources-feedback">
          <Banner
            tone="success"
            dismissible={false}
            title="Connection saved"
            message={`${saved.label} was saved. ${savedCopy(saved)}`}
          />
        </div>
      ) : null}
      {create.isError ? (
        <div role="alert" className="sources-feedback">
          <Banner
            tone="danger"
            dismissible={false}
            title="The connection was not saved"
            message={readThrownErrorMessage(
              create.error,
              'The server did not accept the connection.'
            )}
          />
        </div>
      ) : null}
      <form
        className="sources-form"
        onSubmit={event => {
          event.preventDefault();
          if (canSubmit) create.mutate();
        }}
      >
        <FormField
          label="Provider"
          helper="Each provider is read through its own API, with the scopes listed below."
        >
          <select
            className="sources-select rb-focus-ring"
            value={provider}
            onChange={event => chooseProvider(event.target.value as SourceProvider)}
          >
            {SOURCE_PROVIDER_IDS.map(id => (
              <option key={id} value={id}>
                {PROVIDER_GUIDES[id].label}
              </option>
            ))}
          </select>
        </FormField>
        <FormField label="Connection label" helper="How this connection appears in the list." required>
          <Input
            value={label}
            onChange={event => setLabel(event.target.value)}
            placeholder="Support conversations"
          />
        </FormField>
        <FormField label={guide.locatorLabel} helper={guide.locatorHelp} required>
          <Input
            value={locator}
            onChange={event => setLocator(event.target.value)}
            placeholder={guide.locatorPlaceholder}
          />
        </FormField>
        {guide.tokenRequired ? (
          <FormField label="Access token" helper={guide.tokenHelp} required>
            <Input
              type="password"
              autoComplete="off"
              value={token}
              onChange={event => setToken(event.target.value)}
              placeholder="Paste the token"
            />
          </FormField>
        ) : (
          <p className="rb-type-body-sm sources-muted" data-testid="sources-token-not-required">
            GitHub public repositories are read without a token, so there is nothing to paste here.
          </p>
        )}
        <div>
          <p className="sources-permissions-title">What Binah can read</p>
          <ul
            className="sources-permissions"
            aria-label={`What Binah can read from ${guide.label}`}
          >
            {guide.permissions.map(permission => (
              <li key={permission}>{permission}</li>
            ))}
          </ul>
        </div>
        <Checkbox
          label="I understand that material selected from this source is shared with everyone in this workspace for review."
          description="Only the material Binah proposes is shared. The access token is never shared."
          checked={acknowledged}
          onChange={setAcknowledged}
        />
        <Checkbox
          label="Classify this source's items with our model as well as the rules (optional)."
          description={consent}
          checked={modelAssisted}
          onChange={setModelAssisted}
        />
        <div className="sources-actions">
          <Button
            type="submit"
            label={create.isPending ? 'Saving…' : 'Save connection'}
            icon="check"
            status={create.isPending ? 'loading' : 'idle'}
            disabled={!canSubmit}
            data-testid="sources-create-submit"
          />
          <p className="rb-type-body-sm sources-muted">
            The token is written once and cleared from this form after saving.
          </p>
        </div>
      </form>
    </Card>
  );
}

/**
 * What saving did and did not do. The create response carries the connection's
 * real `last_status`, so a server that queues the first read is not described as
 * "not read yet".
 */
function savedCopy(connection: SourceConnection): string {
  const state = syncState(connection.last_status);
  if (state === 'never') {
    return 'Binah has not read it yet: run the first sync from the list below.';
  }
  if (state === 'queued' || state === 'running') {
    return 'Binah is already reading it: new proposals appear in the list below when it finishes.';
  }
  return 'The list below shows what the server reported for it.';
}

/**
 * The consent sentence the backend serves. The page shows the server's own words
 * when it has them, and a sentence with the same three facts when it does not, so
 * the operator is never shown a setting whose cost was left unsaid.
 */
function useModelAssistConsent(scope: string | null): string {
  const list = useQuery({
    queryKey: sourcesQueryKey(scope),
    queryFn: fetchSourceConnections,
    enabled: Boolean(scope),
    retry: false,
  });
  return list.data?.modelAssistConsent || MODEL_ASSIST_FALLBACK;
}

function ConnectionList({ scope }: { scope: string | null }) {
  const connections = useQuery({
    queryKey: sourcesQueryKey(scope),
    queryFn: fetchSourceConnections,
    enabled: Boolean(scope),
    retry: false,
  });

  return (
    <Card>
      <div className="sources-card__head">
        <div>
          <h2 className="rb-type-title-sm">Connections</h2>
          <p className="rb-type-body-sm sources-muted">
            Pausing a connection stops Binah reading it. It does not remove material already
            proposed.
          </p>
        </div>
        <a className="sources-link" href={REVIEW_QUEUE_PATH}>
          Review new proposals
        </a>
      </div>
      {connections.isPending ? (
        <p className="rb-type-body-sm sources-muted" role="status">
          Reading your connections…
        </p>
      ) : connections.isError ? (
        <div className="sources-inline-error" role="alert">
          <p className="rb-type-body-sm">
            Your connections could not be read:{' '}
            {readThrownErrorMessage(connections.error, 'the server did not answer.')}
          </p>
          <Button
            label="Try again"
            variant="ghost"
            size="sm"
            onClick={() => void connections.refetch()}
          />
        </div>
      ) : connections.data.connections.length === 0 ? (
        <EmptyState
          glyph="integrations"
          title="No source is connected"
          body="Connect Slack, HubSpot or a public GitHub repository above. Binah proposes what it reads; nothing is shared until a reviewer accepts it."
        />
      ) : (
        <ul className="sources-list">
          {connections.data.connections.map(connection => (
            <ConnectionRow key={connection.id} connection={connection} scope={scope} />
          ))}
        </ul>
      )}
    </Card>
  );
}

function ConnectionRow({
  connection,
  scope,
}: {
  connection: SourceConnection;
  scope: string | null;
}) {
  const queryClient = useQueryClient();
  const [notice, setNotice] = useState<Notice | null>(null);
  const guide: ProviderGuide = providerGuide(connection.provider);
  const state = syncState(connection.last_status);

  function merge(updated: SourceConnection) {
    queryClient.setQueryData<SourceList>(sourcesQueryKey(scope), current =>
      current
        ? {
            ...current,
            connections: current.connections.map(row =>
              row.id === updated.id ? updated : row
            ),
          }
        : current
    );
  }

  const model = useMutation({
    mutationFn: (model_assisted: boolean) =>
      updateSourceConnection(connection.id, { model_assisted }),
    onSuccess: updated => {
      merge(updated);
      setNotice({
        tone: 'info',
        message: updated.model_assisted
          ? 'Model assistance is on. The next scheduled read may use your model, which can incur charges.'
          : 'Model assistance is off. Items are classified by rules only.',
      });
    },
    onError: error => {
      setNotice({
        tone: 'danger',
        message: `The change was not saved: ${readThrownErrorMessage(error, 'the request failed.')}`,
      });
    },
  });

  const pause = useMutation({
    mutationFn: (enabled: boolean) => updateSourceConnection(connection.id, { enabled }),
    onSuccess: updated => {
      merge(updated);
      setNotice({
        tone: 'info',
        message: updated.enabled
          ? 'Resumed. Binah will read this source on the next sync.'
          : 'Paused. Binah will not read this source until you resume it.',
      });
    },
    onError: error => {
      setNotice({
        tone: 'danger',
        message: `The change was not saved: ${readThrownErrorMessage(error, 'the request failed.')}`,
      });
    },
  });

  const sync = useMutation({
    mutationFn: () => syncSourceConnection(connection.id),
    onSuccess: updated => {
      merge(updated);
      const outcome = syncOutcome(updated);
      setNotice({
        tone: outcome.tone === 'danger' ? 'danger' : 'info',
        message: outcome.message,
      });
    },
    onError: error => {
      setNotice({
        tone: 'danger',
        message: `The sync did not start: ${readThrownErrorMessage(error, 'the request failed.')}`,
      });
    },
  });

  const syncLabel =
    state === 'partial' ? 'Continue sync' : state === 'failed' ? 'Try sync again' : 'Sync now';

  return (
    <li className="sources-connection" data-testid={`source-row-${connection.id}`}>
      <div className="sources-connection__head">
        <div className="sources-connection__title">
          <h3 className="rb-type-body">{connection.label}</h3>
          <Pill label={guide.label} tone="neutral" size="sm" />
          <Pill label={statusLabel(connection)} tone={statusTone(state)} size="sm" />
        </div>
        <code className="sources-connection__locator">{connection.locator}</code>
      </div>
      <p className="rb-type-body-sm sources-muted">{lastSyncLine(connection)}</p>
      <p className="rb-type-body-sm sources-muted">{proposalLine(connection)}</p>
      {connection.last_error ? (
        <p className="rb-type-body-sm sources-error" data-testid="source-last-error">
          Last error: {connection.last_error}
        </p>
      ) : null}
      {!connection.enabled ? (
        <p className="rb-type-body-sm sources-muted">
          Paused, so Binah will not read this source. Resume it to sync.
        </p>
      ) : null}
      <div className="sources-actions">
        <Button
          label={sync.isPending ? 'Syncing…' : syncLabel}
          variant="secondary"
          size="sm"
          icon="refresh"
          status={sync.isPending ? 'loading' : 'idle'}
          disabled={!connection.enabled || sync.isPending}
          onClick={() => sync.mutate()}
          data-testid={`source-sync-${connection.id}`}
        />
        <Button
          label={connection.enabled ? 'Pause' : 'Resume'}
          variant="ghost"
          size="sm"
          icon="none"
          status={pause.isPending ? 'loading' : 'idle'}
          disabled={pause.isPending}
          onClick={() => pause.mutate(!connection.enabled)}
          data-testid={`source-toggle-${connection.id}`}
        />
        <Button
          label={connection.model_assisted ? 'Turn model assistance off' : 'Turn model assistance on'}
          variant="ghost"
          size="sm"
          icon="none"
          status={model.isPending ? 'loading' : 'idle'}
          disabled={model.isPending}
          onClick={() => model.mutate(!connection.model_assisted)}
          data-testid={`source-model-${connection.id}`}
        />
        <a className="sources-link" href={REVIEW_QUEUE_PATH}>
          Review proposals
        </a>
      </div>
      <p className="rb-type-body-sm sources-muted" data-testid={`source-model-state-${connection.id}`}>
        {modelStateLabel(connection.model_assisted ? connection.model_state : 'not_requested')}
        {connection.model_reason ? ` (${connection.model_reason})` : ''}
      </p>
      {notice ? (
        <p
          className={`rb-type-body-sm ${notice.tone === 'danger' ? 'sources-error' : 'sources-notice'}`}
          role={notice.tone === 'danger' ? 'alert' : 'status'}
        >
          {notice.message}
        </p>
      ) : null}
    </li>
  );
}

const STATUS_LABELS = {
  never: 'Not synced yet',
  queued: 'Queued',
  running: 'Syncing',
  succeeded: 'Synced',
  partial: 'Partly synced',
  failed: 'Sync failed',
  unknown: 'Reported',
} as const;

function statusLabel(connection: SourceConnection): string {
  const state = syncState(connection.last_status);
  return state === 'unknown' ? connection.last_status : STATUS_LABELS[state];
}

function statusTone(
  state: ReturnType<typeof syncState>
): 'neutral' | 'info' | 'success' | 'warning' | 'danger' {
  switch (state) {
    case 'succeeded':
      return 'success';
    case 'partial':
      return 'warning';
    case 'failed':
      return 'danger';
    case 'queued':
    case 'running':
      return 'info';
    default:
      return 'neutral';
  }
}

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

function lastSyncLine(connection: SourceConnection): string {
  const state = syncState(connection.last_status);
  const at = connection.last_synced_at ? formatInstant(connection.last_synced_at) : '';
  if (state === 'never') return 'Binah has not read this source yet.';
  if (state === 'succeeded') return at ? `Last sync finished ${at}.` : 'The last sync finished.';
  if (state === 'partial')
    return at
      ? `The last sync stopped partway at ${at}. It resumes from the last checkpoint.`
      : 'The last sync stopped partway. It resumes from the last checkpoint.';
  if (state === 'failed')
    return at ? `The last sync failed at ${at}.` : 'The last sync failed.';
  if (state === 'queued') return 'A sync is queued and has not started.';
  if (state === 'running') return 'A sync is running now.';
  return `The server reported “${connection.last_status}”.`;
}

function proposalLine(connection: SourceConnection): string {
  const state = syncState(connection.last_status);
  if (state === 'never') return 'Nothing has been proposed yet.';
  if (connection.last_count === 0) return 'The last sync proposed no new material.';
  return `${plural(connection.last_count, 'new proposal is', 'new proposals are')} waiting for review from the last sync.`;
}

function syncOutcome(connection: SourceConnection): { tone: NoticeTone | 'success' | 'warning' | 'danger'; message: string } {
  const state = syncState(connection.last_status);
  const proposals = plural(
    connection.last_count,
    'new proposal is',
    'new proposals are'
  );
  if (state === 'succeeded') {
    return connection.last_count > 0
      ? { tone: 'success', message: `Sync finished. ${proposals} waiting for review.` }
      : { tone: 'success', message: 'Sync finished. No new material was proposed.' };
  }
  if (state === 'partial') {
    return {
      tone: 'warning',
      message: `Sync finished partway. ${proposals} waiting for review so far. Continue the sync to read the rest.`,
    };
  }
  if (state === 'failed') {
    return {
      tone: 'danger',
      message: `The sync failed${connection.last_error ? `: ${connection.last_error}` : '.'}`,
    };
  }
  if (state === 'queued') {
    return {
      tone: 'info',
      message:
        'Sync queued. Binah has not read this source yet; new proposals appear when it finishes.',
    };
  }
  if (state === 'running') {
    return {
      tone: 'info',
      message: 'Sync is running. New proposals appear when it finishes.',
    };
  }
  if (state === 'never') {
    return { tone: 'info', message: 'Not synced yet. Binah has not read this source.' };
  }
  return {
    tone: 'info',
    message: `The last sync reported “${connection.last_status}”. Binah has not confirmed that it finished.`,
  };
}
