# knowledge_assistant

The assistant-facing Knowledge boundary: grounded reads over accepted Company Brain
pages, citations with follow-ups by page id, a bounded search allowance, proposals
that wait for review, and append-only receipts.

Extracted from Aria's knowledge tools and mounts in the source tree
(`ai_agents/brain_finder_tool.py`, `ai_agents/brain_copilot_tools.py`,
`ai_agents/aria_brain_followups.py`, `ai_agents/knowledge_read_budget.py`, and the
`_brain_finder_tools` / `_brain_copilot_tools` admission in
`ai_agents/platform_chat_service.py`).

## What it owns

| Module | Responsibility |
| --- | --- |
| `scope.py` | Who is reading: server-derived actor, membership-resolved access grants, the Context Profile lens refusal, the question limit |
| `finder.py` | Searches the workspace catalog, applies the selected Context Profile and records ranked results and citations. |
| `retrieval.py` | The grounded read: accepted-page search, then each page read **by id** through the canonical door |
| `citations.py` | The one citable shape (`[accepted: Title](/knowledge?page=brain:<id>)`) and the parser that reads an answer's citations back |
| `followups.py` | Dispute and provenance classification, and the two replies built from the page the last answer cited |
| `budget.py` | The read-budget classification (time vs size vs real denial) and the per-conversation search allowance |
| `proposals.py` | `propose_brain_knowledge` parity: a proposal is created `proposed` and is never accepted here |
| `mounts.py` | Which Knowledge tools a turn may mount, with the source's refusal order |
| `receipts.py` / `models.py` | The append-only receipt: served pages, budget, proofs, and what it does not prove |

## Routes

The project mounts these endpoints at `/api/assistant/`.

| URL | Method | Purpose |
| --- | --- | --- |
| `api/assistant/scope/` | GET | What this reader may mount and why; the conversation limits |
| `api/assistant/query/` | POST | Grounded read → citations + receipt |
| `api/assistant/finder/` | POST | Searches related catalog entries and reports whether the judgment provider ranked them. |
| `api/assistant/follow-up/` | POST | The cited page read again by id, plus a dispute's reply |
| `api/assistant/proposals/` | POST | Files a proposal for review (never accepts it) |
| `api/assistant/receipts/` | GET | Bounded page of this conversation's receipts |
| `api/assistant/receipts/<uuid>/` | GET | One receipt |

All are same-origin, session-cookie authenticated, CSRF-protected by the project's
middleware, and tenant-bound from the request (never from a payload). `query/`, `finder/` and
`follow-up/` use `IsOrganizationMemberViewerWriteExempt` because they are POST-shaped
reads; `proposals/` uses `IsOrganizationMember` because it writes.

## Running the assistant

The web application mounts the assistant at `/ask`. Sign in to a workspace and search for the subject of an accepted page. Follow its citation to open the stored page. **Find related pages** searches the workspace catalog under the selected Context Profile. Finder records whether the optional judgment provider ranked the results and rechecks each native page before returning a citation.

The assistant uses Binah’s Django settings, PostgreSQL policies and workspace model configuration. See the [product setup guide](../../README.md). From `backend/`, run `python -m pytest knowledge_assistant/tests` with a disposable PostgreSQL test database configured using the product settings.
