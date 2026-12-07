# Binah system architecture

Binah is a self-hosted organizational memory engine built on Django, PostgreSQL 16, Redis, Celery, and React. Every shared fact moves through explicit intake, human review, immutable revision storage, and grant-scoped retrieval with append-only read receipts.

## Runtime topology

The Compose distribution in `compose.yaml` splits responsibilities across six services so the HTTP tier and background workers never hold migration privileges.

```mermaid
flowchart LR
    WEB["web (nginx + React SPA)"] -->|"/api/* (same-origin cookie + CSRF)"| API["api (Gunicorn + Django)"]
    API -->|"binah_app (NOBYPASSRLS)"| PG["db (PostgreSQL 16 + pg_trgm)"]
    API -->|"enqueue jobs"| REDIS["redis (Redis 7 AOF)"]
    BEAT["beat (Celery Beat)"] --> REDIS
    REDIS --> WORKER["worker (Celery Worker)"]
    WORKER -->|"binah_app (NOBYPASSRLS)"| PG
    MIGRATE["migrate (one-shot)"] -->|"binah_migrate"| PG
```

`deployment/configure.py` generates four independent secrets in `.env`: `DJANGO_SECRET_KEY`, `BINAH_DB_PASSWORD`, `BINAH_MIGRATION_PASSWORD`, and a Fernet `BINAH_PROVIDER_SECRET_KEY` for encrypted workspace provider credentials.

## Database isolation and Row-Level Security

Tenant isolation is enforced in PostgreSQL, not only in application queries.

1. `deployment/init-db.sh` creates the `binah_app` role with `LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`. The `api`, `worker`, and `beat` containers connect exclusively as `binah_app`.
2. Schema migrations run in the separate `migrate` service under `binah_migrate`.
3. `backend/binah/sessions.py` implements `GET /api/health/`, which queries `pg_roles` for `rolsuper` and `rolbypassrls` on `current_user`. If the runtime database role can bypass Row-Level Security, the health endpoint returns HTTP `503` and refuses traffic.
4. `backend/binah/migrations/0001_workspace_policies.py` and the per-app tenancy migrations attach PostgreSQL policies matching `organization_id::text = current_setting('app.org_id', true)`. Reads and writes fail closed when no organization is bound to the transaction.
5. `tenancy.middleware.TenantContextMiddleware` derives the organization from the authenticated user's active membership rather than from request JSON. Background jobs bind `app.org_id` transaction-locally inside each database unit through `task_outbox`.

## Backend modules

Each backend app in `backend/` owns one bounded part of the lifecycle.

| App | Primary routes or entry points | Responsibility |
| --- | --- | --- |
| `binah` | `/api/health/`, `/api/session/`, `bootstrap_workspace`, `configure_knowledge_model` | Standalone Django settings, cookie session auth, CSRF enforcement, RLS health guard, and workspace setup commands. |
| `organization_knowledge` | `/api/v1/organization-knowledge/` | Source ingestion, proposal review queue, immutable revisions (`KnowledgeRevision`, `AcceptedKnowledgeRevision`, `BrainPageRevision`), append-only receipts (`KnowledgeAccessReceipt`), wiki catalog, typed graph links, snapshots, retention, reflection, consolidation, nightly dreaming, and portable bundles. |
| `knowledge_assistant` | `/api/assistant/query/`, `/api/assistant/finder/` | Grant-scoped accepted-page search and Jev-ranked retrieval with a shared 12-second deadline and explicit unjudged fallback labeling. |
| `trainer` | `/api/v1/trainer/` | Pairwise human preference sessions, model pre-screening, comparison assignments, learned ranking weight application, recentering, and calibration audit history. |
| `learning_support` | Internal service layer | Workspace and member preference models, comparison edit storage, and preference learning events. |
| `context_profiles` | `/api/v1/context-profiles/` | Workspace Context Profiles, active lenses, and profile selection rules. |
| `connected_sources` | `/api/v1/sources/` | Scheduled and on-demand pulls from external repositories and web sources into the same review queue. |
| `knowledge_inputs` | `/api/v1/knowledge-inputs/` | Organization-bound external input and output connector bindings with versioned receipts. |
| `binah_providers` | Internal service layer | Fernet-encrypted workspace model settings, SSRF-checked page fetching, actor-private notes, and reflection/dreaming provider hooks. |
| `task_outbox` | Celery task base classes and sweepers | Transactional outbox admission, segmented non-transactional external calls, and tenant-bound execution leases. |
| `tenancy` and `users` | Middleware and auth models | Organization memberships, platform role resolution, and PostgreSQL tenant session binding. |

## Knowledge lifecycle

A source record, a proposed change, and an accepted page or claim have separate lifetimes.

1. **Intake.** Contributors submit pasted text, PDFs, transcripts, web pages, connected source pulls, or portable bundles. Personal notes stay in an actor-private store (`binah_providers`). Shared submissions enter the review queue as proposals.
2. **Optional model-assisted filing.** When `JEV_DECISIONS_API_KEY` is configured, **Let Binah sort it** sends the selected statement and title hint to the Jev Decisions API to propose one of the seven filing categories. A separately configured workspace completion model (`configure_knowledge_model`) can select a supporting sentence from the source text, keeping quotation selection separate from category classification.
3. **Human review and supersession.** Reviewers preview each proposal against its current base version (`preview_token` and `base_version`) before accepting or returning it. Accepting a revision preserves prior revisions, evidence links, and decision records so corrections and retractions remain auditable.
4. **Grant-scoped retrieval and read receipts.** Every read checks organization membership and actor grants before returning titles or snippets. `KnowledgeAccessReceipt` stores an append-only row per read with `request_id`, `actor_id`, `permission_scope`, `purpose`, `operation`, `status`, `request_hash`, `result_hash`, `served_claim_ids`, and enforced budgets.
5. **Preference training.** Administrators create Trainer sessions tied to a Context Profile, run pre-screening, and assign pairwise comparisons to workspace members. Applied preferences update workspace context weights and record a calibration history entry.
6. **Background maintenance.** Celery workers run organization-scoped retention cleanup, graph snapshot rebuilds, bounded-window reflection, consolidation, and nightly dreaming (`run_dreaming_night`). Reflection outputs enter human review as candidates rather than mutating accepted knowledge directly.

## Frontend architecture

The frontend in `frontend/` is a standalone React 19, TypeScript, Vite, and TanStack Query single-page application.

- **Surfaces.** `/knowledge` renders the wiki catalog, reader, graph canvas, review queue, and dreaming panel. `/ask` queries accepted knowledge with citations. `/sources` manages connected inputs. `/trainer` manages pairwise calibration sessions and audit logs.
- **Session and CSRF.** `frontend/src/data/session.ts` reads `GET /api/session/` to obtain the `csrftoken` cookie and posts `X-CSRFToken` on mutations. A stale-token `403` retries once after refreshing the cookie. An origin-check `403` fails immediately without retrying.
- **Cross-tenant cache clearing.** `resetTenantCache` clears every cached query entry except `['session']` on sign-in and sign-out so switching accounts in one browser tab cannot display a previous workspace's cached payloads.
- **Reverse proxy.** `frontend/nginx.conf` serves the built static assets on port 80 and forwards `/api/` to `API_PROXY_TARGET` without rewriting cookie paths.

## Portable bundles

Workspaces can export and import source-backed knowledge across installations using management commands.

- `python manage.py export_brain_bundle --help` exports a workspace bundle with provenance.
- `python manage.py load_brain_bundle --help` runs a dry run first and prints a change digest. Applying the load requires passing that same digest explicitly.

## Verification boundaries

- `backend/binah/tests/test_workspace.py` exercises CSRF-protected cookie authentication, proposal creation, review preview and acceptance, revision history, logout, and cross-tenant denial against real PostgreSQL migrations.
- `backend/binah/tests/test_workspace_policies.py` verifies PostgreSQL Row-Level Security under a dynamically created non-owner role across unbound and tenant-bound transactions.
- `frontend/src/**/*.test.ts*` tests session CSRF handling, workspace adapters, reader state, wiki contracts, and UI flows under Vitest and MSW.
