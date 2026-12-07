# Binah

**Governed organizational memory engine for humans and AI agents.**

Binah enforces PostgreSQL Row-Level Security under a `NOBYPASSRLS` role, gates shared writes through human-reviewed source-quoted proposals with supersession, and appends immutable retrieval read receipts. Built on Django 5.2, React 19, PostgreSQL 16, and Redis, it also pairs a pairwise human preference Trainer with Jev decision-model-ranked retrieval and background consolidation ("nightly dreaming").

[![CI](https://github.com/MarkLernReBar/binah/actions/workflows/ci.yml/badge.svg)](https://github.com/MarkLernReBar/binah/actions/workflows/ci.yml)
![Stack](https://img.shields.io/badge/stack-Django%205.2%20%2B%20React%2019%20%2B%20PostgreSQL%20RLS-1f6feb)
![Docker Compose](https://img.shields.io/badge/runtime-Docker%20Compose-2496ed)
![Verified Tests](https://img.shields.io/badge/verified%20tests-777%20frontend%20%2B%20531%20backend-2ea043)
![License](https://img.shields.io/badge/license-MIT-blue)

## Why standard approaches break

| Organizational memory failure | Generic vector RAG and unreviewed wikis | What Binah enforces mechanically |
| --- | --- | --- |
| Unreviewed or hallucinated memory writes | Agents write extracted chunks straight into a shared vector store or wiki page with no approval boundary or diff check. | Shared submissions enter `/api/v1/organization-knowledge/brain/review-queue/` as source-quoted proposals (`KnowledgeCandidate`). Acceptance checks `preview_token` and `base_version`, and keeps prior versions addressable via `KnowledgeRevision`, `AcceptedKnowledgeRevision`, and `BrainPageRevision`. |
| Cross-tenant RLS bypasses | Application code filters by `tenant_id` in ORM queries while connecting as a superuser or table owner, so one missed filter leaks rows across organizations. | `deployment/init-db.sh` creates `binah_app` with `NOBYPASSRLS`, `0001_workspace_policies.py` enforces `organization_id::text = current_setting('app.org_id', true)`, and `GET /api/health/` returns HTTP `503` if `current_user` has `rolsuper` or `rolbypassrls`. |
| Uncited agent answers without read receipts | Retrieval returns top-k text blobs with no durable record of what the caller was allowed to read or which claims were served. | Catalog reads verify workspace membership and actor grants before returning titles or snippets. `KnowledgeAccessReceipt` appends an immutable row storing `request_id`, `actor_id`, `permission_scope`, `request_hash`, `result_hash`, and `served_claim_ids`. |
| Static, uncalibrated retrieval weights | One global similarity threshold ranks every workspace identically, with no structured loop for humans to teach preference tradeoffs. | Trainer (`/trainer`, `/api/v1/trainer/`) assigns pairwise comparisons tied to a `ContextProfile`, runs model pre-screening, applies calibrated ranking weights, and logs every change in calibration history. |
| Decaying stale knowledge without consolidation | Contradictory notes, stale facts, and duplicated pages accumulate forever because no background process reconciles them. | Celery worker and beat schedules run workspace-scoped retention, graph snapshot rebuilds, bounded-window reflection, consolidation, and nightly dreaming (`run_dreaming_night`). Generated candidates enter human review instead of mutating accepted pages directly. |

## Architecture

```mermaid
flowchart LR
    ACTORS["Contributors and Agents"] --> INTAKE["Intake and Proposal Review"]
    INTAKE -->|"accepted revisions + grants"| PG["PostgreSQL (binah_app NOBYPASSRLS)"]
    PG -->|"enqueue org-scoped units"| REDIS["Redis + Celery Worker (Reflection, Consolidation, Nightly Dreaming)"]
    REDIS -->|"review candidates + snapshots"| INTAKE
    PG --> ASK["Ask (Grant-Scoped Retrieval + Jev Ranking + Read Receipts)"]
    PG --> TRAINER["Trainer (Pairwise Human Comparisons)"]
    TRAINER -->|"calibrated context weights"| PG
```

The nginx web container serves the React application and proxies `/api/` to Gunicorn and Django over same-origin session cookies with CSRF protection. Schema migrations run in a separate one-shot container under `binah_migrate` so neither the HTTP server nor Celery workers hold table-owner privileges. Read [docs/architecture.md](docs/architecture.md) for the module map, RLS policy layout, and verification boundaries.

## Run locally

The local distribution uses Docker Compose v2 and Python 3 for one-time secret generation. Run these commands from the repository root.

```sh
python3 deployment/configure.py
docker compose up --build -d
docker compose logs migrate
docker compose exec api python manage.py bootstrap_workspace \
  --org-name "Example Workspace" --org-slug example \
  --email admin@example.test --role admin
```

1. Open [http://localhost:8080](http://localhost:8080) and sign in with the email and password you entered during bootstrap.
2. Bootstrap creates the default `ContextProfile` and the initial serving wiki index.
3. Run `bootstrap_workspace` again with another email and `--role user` to add a contributor who can submit proposals for review.
4. Set `BINAH_PORT` in `.env` to change the loopback web port.

`deployment/configure.py` writes four independent secrets into `.env` with `0600` permissions. Keep `.env` private and backed up with your database because changing `BINAH_PROVIDER_SECRET_KEY` requires re-encrypting stored workspace provider keys.

For an HTTPS deployment behind a trusted TLS-terminating proxy, set `BINAH_ALLOWED_HOSTS`, the exact origin in `BINAH_TRUSTED_ORIGINS`, and `BINAH_HTTPS=1`.

## Verify locally

Run the full containerized workspace acceptance suite against a temporary PostgreSQL 16 database after generating `.env`.

```sh
docker compose --profile test run --build --rm test
```

The acceptance suite in `backend/binah/tests/` exercises CSRF-protected cookie authentication, contributor proposal submission, review preview and acceptance, revision history, logout, cross-tenant denial, and PostgreSQL RLS enforcement under a non-owner database role.

You can also run the backend syntax check, Django system check, non-database unit tests, and the full frontend suite without Docker.

```sh
python3 -m compileall -q backend
mypy backend/organization_knowledge/registries.py --ignore-missing-imports
cd frontend && npm ci && npm run type-check && npm run lint -- --max-warnings 0 && npm run test && npm run build
```

Observed output from CI and local verification on this repository:

```text
frontend: 44 test files passed, 777 tests passed (vitest run), tsc -b clean, eslint 0 warnings, vite build clean
backend:  compileall clean, mypy registries clean, manage.py check 0 issues, 524 non-DB unit tests passed (33 files), 7 PostgreSQL 16 RLS acceptance tests passed (binah/tests)
```

## Optional model-assisted intake and retrieval

Manual entry, review, storage, revision history, and direct cited lookup work without any model credentials.

To enable a workspace completion model for sentence selection and reflection, store an encrypted workspace key with `configure_knowledge_model`.

```sh
docker compose exec api python manage.py configure_knowledge_model \
  --workspace example --provider openai --model MODEL_ID
```

For a self-hosted server that exposes the OpenAI chat-completions API, pass `--provider openai_compatible --base-url http://model:8000/v1 --model MODEL_ID` using an address reachable from the `api` and `worker` containers.

To enable Jev decision-model sorting and ranked retrieval, set `JEV_DECISIONS_API_KEY` in `.env` to an OpenRouter key with access to the Decisions API, then run `docker compose up -d`.

1. In **Add knowledge**, select **Let Binah sort it**. Jev proposes one of the seven filing categories from the selected statement and title hint, showing a suggestion, an uncertain result, or an unavailability reason. When a workspace extraction model is configured, it selects a supporting sentence from the source while keeping quotation extraction separate from category filing.
2. Confirm or adjust the category, folder, statement, and source, then select **Send for review**. Accepted pages store the confirmed category, supporting quote, and source-linked claim.
3. In **Ask**, select **Find related pages** for Jev-ranked retrieval. Binah pre-filters pages by the caller's grants, asks Jev to rank candidates within a shared 12-second deadline, and returns citations to accepted pages. If Jev is unavailable, Finder labels results as unjudged while **Search the Brain** stays available for direct lookup.

## How knowledge moves through Binah

- **Intake and review.** Add Knowledge accepts pasted text, PDFs, transcripts, public web pages, connected source pulls, and portable Brain bundles. Personal notes live in an actor-private store, and shared proposals enter the review queue.
- **Publication and correction.** Reviewers preview changes against the current base version before accepting or returning them. Accepted revisions, evidence links, supersession, restoration, and decisions stay in an immutable audit trail.
- **Retrieval and receipts.** The wiki catalog provides search, typed links, backlinks, graph neighborhoods, revision comparison, and export. Every read enforces organization and actor grants and writes a `KnowledgeAccessReceipt`.
- **Ask and Trainer.** Ask serves cited answers from accepted workspace knowledge. Trainer lets administrators create pairwise calibration sessions for a `ContextProfile`, run pre-screening, collect member comparisons, apply learned context weights, and audit calibration history.
- **Governance and background work.** Workspaces track candidates, identity reviews, conflicting claims, access grants, open loops, provenance, and maintenance proposals. Celery schedules run retention cleanup, graph snapshots, reflection, consolidation, and nightly dreaming per organization.
- **Portable bundles and connectors.** External systems can call the Knowledge HTTP API, bind typed inputs under `/api/v1/knowledge-inputs/`, or exchange bundles via `export_brain_bundle` and `load_brain_bundle` with digest-verified dry runs.

<!-- PORTFOLIO_STACK_START -->
## Part of the Proof-Carrying Agents stack

This repository belongs to **Layer 3. Governed memory, proactive loops, and operator workspaces** in Mark Lerner's open-source [Proof-Carrying Agents portfolio](https://github.com/MarkLernReBar). Every repository replaces prompt guesswork with a mechanical check you can verify offline.

| Repository | Mechanical guarantee |
| --- | --- |
| [proactive-agent-loop](https://github.com/MarkLernReBar/proactive-agent-loop) | Self-hosted proactive agent runtime with quiet attention budgets, nightly dreaming, 2-hop procedural graphs, and skill ablation linting |
| [living-rulebook](https://github.com/MarkLernReBar/living-rulebook) | Human-in-the-loop rule calibration from spreadsheet and English edits to frozen scenario forks, AST logic docs, and SHA-256 bundles |
| **binah** (this repo) | Full-stack RLS organizational memory engine with pairwise Trainer and nightly consolidation |
| [langgraph-tenant-memory](https://github.com/MarkLernReBar/langgraph-tenant-memory) | PgBouncer-safe SET LOCAL LangGraph pools and grant-monotonic 4-window memory mounts |
| [scoped-agent-kg](https://github.com/MarkLernReBar/scoped-agent-kg) | Transactional Neo4j agent KG with NodeIndexSeek tenant lenses and canonical edge dedup |
| [decisions-harness](https://github.com/MarkLernReBar/decisions-harness) | 19-ADR operator agent workspace with live source-backed artifacts and step rewind |

Explore all 6 layers and the complete 50-repository architecture map on the [MarkLernReBar profile](https://github.com/MarkLernReBar).
<!-- PORTFOLIO_STACK_END -->

## License

MIT License. Copyright (c) 2026 Mark Lerner. See [LICENSE](LICENSE).
