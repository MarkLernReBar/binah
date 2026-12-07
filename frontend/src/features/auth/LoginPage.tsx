/**
 * Sign-in.
 *
 * Same-origin Django session: the form posts to `/api/session/login/` through
 * `data/session.ts`, which undertakes the CSRF dance the backend expects. There is
 * no client-side credential check and no bypass path — if the server does not
 * establish a session, this page stays on screen and says what the server said.
 */
import { useState, type FormEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { ApiClientError, requestJson } from '@/data/apiClient';
import { readThrownErrorMessage } from '@/data/httpErrors';
import { login, SESSION_BASE_URL, SESSION_REQUEST_PATH } from '@/data/session';
import { SESSION_QUERY_KEY } from '@/data/useSession';
import { resetTenantCache } from '@/app/AppProviders';
import { Button, FormField, Input } from '@/design-system';
import '@/features/auth/login.css';

export function LoginPage() {
  const queryClient = useQueryClient();
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    setError(null);
    try {
      const session = await login(username, password);
      if (!session.authenticated) {
        // A 200 that does not establish a session is a refusal, not a success.
        setError('The server did not sign this account in. Check the username and password.');
        return;
      }
      // A different operator on this tab starts with no reads from the previous
      // one, so nothing the last tenant read can surface under this session.
      resetTenantCache(queryClient);
      queryClient.setQueryData(SESSION_QUERY_KEY, session);
    } catch (caught) {
      setError(
        caught instanceof ApiClientError && caught.status === 401
          ? 'That username and password were not accepted.'
          : readThrownErrorMessage(caught, 'Sign-in failed. Try again.')
      );
      // The refusal may have rotated the CSRF cookie; re-reading the session keeps
      // the next attempt on a live token.
      await requestJson<unknown>(SESSION_REQUEST_PATH, { baseUrl: SESSION_BASE_URL }).catch(
        () => undefined
      );
    } finally {
      setPending(false);
    }
  }

  return (
    <div className="binah-login" data-testid="login-page">
      <main className="binah-login__panel">
        <header className="binah-login__header">
          <p className="rb-type-overline">Binah</p>
          <h1 className="rb-type-title">Sign in</h1>
          <p className="rb-type-body-sm binah-login__copy">
            Company Brain reads the knowledge your company has already recorded. Sign in with your
            organization account.
          </p>
        </header>
        <form className="binah-login__form" onSubmit={submit} noValidate>
          <FormField label="Username" helper="" controlId="binah-username">
            <Input
              id="binah-username"
              name="username"
              autoComplete="username"
              autoFocus
              value={username}
              onChange={event => setUsername(event.target.value)}
              disabled={pending}
            />
          </FormField>
          <FormField label="Password" helper="" controlId="binah-password">
            <Input
              id="binah-password"
              name="password"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={event => setPassword(event.target.value)}
              disabled={pending}
            />
          </FormField>
          {error ? (
            <p className="binah-login__error" role="alert" data-testid="login-error">
              {error}
            </p>
          ) : null}
          <Button
            type="submit"
            label={pending ? 'Signing in…' : 'Sign in'}
            icon="arrow"
            status={pending ? 'loading' : 'idle'}
            disabled={pending || !username.trim() || !password}
            data-testid="login-submit"
          />
        </form>
      </main>
    </div>
  );
}
