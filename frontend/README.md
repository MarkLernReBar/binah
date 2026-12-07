# Binah frontend

The Company Brain product: a signed-in React application over the extracted
KnowledgeWorkspace / Company Brain / Wiki surfaces, plus the governance and
knowledge-graph UI that ships with them.

This directory is standalone. It owns its own build, lockfile, Docker image, and
routing, and communicates exclusively with the Binah Django API over same-origin
cookie sessions.

## What it is

- **Knowledge** at `/knowledge` — the Company Brain, with the library
  reader, graph view, Brain review/dreaming, Wiki pages, profiles, sources,
  review queue and context comparison as its tabs and panels.
- **Ask** at `/ask` retrieves accepted knowledge with citations. **Trainer** at `/trainer` exposes calibration and its audit trail.
- **Session**: same-origin Django cookie session behind `/api/session/`.
  Sign-in, sign-out, tenant and role readback are the shell's job; every content
  read goes to the Knowledge endpoints under `/api/v1/` on the same origin.
- **One layout contract**: a 68px header and a `main` element that publishes
  `--rb-main-gutter` / `--rb-main-gutter-bottom`. `KnowledgeWorkspace.css` was
  measured against exactly that and gives the padding back with negative margins,
  so the page fills the content box at every width.

## Run it

```sh
npm ci
npm run dev            # http://localhost:5173, proxies /api/
npm run build          # typecheck (tsc -b) then vite build -> dist/
npm run build:only     # bundle only
npm run test           # vitest
npm run lint
```

The dev server and `vite preview` proxy `/api/` to
`VITE_API_PROXY_TARGET` (default `http://localhost:8000`), so a Django backend on
that port gives you a working sign-in form.

### Docker

```sh
docker build -t binah-frontend .
docker run -p 8080:80 -e API_PROXY_TARGET=http://api:8000 binah-frontend
```

The image serves the static bundle from nginx on port 80 and proxies `/api/` to `API_PROXY_TARGET` (default `http://api:8000`, the compose
service name). `nginx.conf` is a template; `docker-entrypoint.d/40-runtime-config.envsh`
renders it before nginx starts, and only `API_PROXY_TARGET` is substituted —
nginx's own `$variables` stay intact.

## The backend contract this expects

| Method | Path | Body | Answer |
| --- | --- | --- | --- |
| GET | `/api/session/` | — | `{ authenticated: true, username, role, organization: { id, name } }` or `{ authenticated: false }` |
| POST | `/api/session/login/` | `{ username, password }` | the authenticated session payload; `400` for a malformed body, `401` for refused credentials |
| POST | `/api/session/logout/` | `{}` | `{ authenticated: false }` |

`/api/session/` must set the `csrftoken` cookie (`@ensure_csrf_cookie`); the login
and logout POSTs are `@csrf_protect` and this client sends `X-CSRFToken` from that
cookie. If the cookie is absent, the frontend reads the session to obtain it. A `403` classified as a stale token is retried once with the rotated
cookie; an origin-check `403` is not retried, because a second identical request
cannot change a trusted-origins gap.

Content reads (all same-origin, session-authenticated):

- `/api/v1/organization-knowledge/…` — workspace, sources, claims, candidates,
  identity reviews, access grants, Brain review queue/pages/dreaming, Wiki
  catalog/reader/graph, maintenance proposals, provenance.
- `/api/v1/context-profiles/…` — context profiles and their lenses.

## Layout

```
src/
  app/            shell: App, AppProviders, route registry, compact-shell hook
  data/           session + identity + entitlements seams, API client, contracts
  design-system/  the 21 design-system components these surfaces use
  features/
    auth/         sign-in surface
    knowledge/    the extracted Company Brain product surface
  lib/time/       display-zone and instant formatting
  styles.css      global sheet, restricted to the classes this product renders
```

See `../docs/architecture.md` for the full backend and frontend system architecture.
