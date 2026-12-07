# knowledge_inputs — the governed intake boundary

Organization Knowledge owns storage, admission and its registries. It does not own
the surfaces that feed it, and in this build those surfaces are external clients.
This app is the boundary between them. It does three things and nothing else:

1. **Supplies the generic registry contracts** the source tree's `ai_learning`,
   `integrations` and `research_tables` apps registered outward — five evidence
   providers, nine claim types, five acceptance authorities, three publishers and
   two outcome observers (`contributions.py`).
2. **Governs a per-organization binding** that says which of those a given client
   surface may submit for, and which accepted outputs it may read back
   (`bindings.py`, `models.py`, `service.py`).
3. **Refuses everything else**, by name, before anything is written or returned.

Nothing consumer-specific lives here. A new client is configuration — a declared
binding — not a code change.

---

## Storage and readback

The installed Organization Knowledge app binds storage at startup in `organization_knowledge/input_bindings.py`. A declared input records a source revision and its evidence. Output bindings read accepted facts, grounded briefs and typed relationships through the canonical Knowledge services.

---

## How a new client uses it

The organization always comes from the authenticated session. `organization_id` is
not a field on any request body and a body that carries one is refused with
`unknown field`.

### 1. An organization administrator declares what the surface may submit

```http
POST /api/v1/knowledge-inputs/bindings/input/
Content-Type: application/json

{
  "key": "call_transcript_intake",
  "version": "v1",
  "surface_key": "brain_training",
  "provider_keys": ["interaction_record_evidence"],
  "object_types": ["conversation_transcript"],
  "claim_types": ["decision_rationale", "next_step_stated"],
  "reason": "pilot with the call-transcript client"
}
```

`200`:

```json
{
  "binding_key": "call_transcript_intake",
  "surface_key": "brain_training",
  "version": "v1",
  "revision": 1,
  "status": "active",
  "decided_by": "41",
  "decision_receipt_ref": "8b449d7f31b2ca60e25f0d6676f636c7",
  "created_at": "2026-12-04T14:04:34+00:00",
  "provider_keys": ["interaction_record_evidence"],
  "object_types": ["conversation_transcript"],
  "claim_types": ["decision_rationale", "next_step_stated"]
}
```

Every value is checked against the shared registry: an unregistered provider, an
object type none of the declared providers publishes, a claim type no publisher
accepts for that surface, or a HIGH-risk claim whose authority is not a domain
module or a person is refused **by name** with `400 invalid_declaration`.

Re-declaring byte-identical content returns the decision already recorded; any
change appends `revision + 1`. The history is never overwritten.

### 2. The client submits evidence

```http
POST /api/v1/knowledge-inputs/events/
Content-Type: application/json

{
  "binding_key": "call_transcript_intake",
  "provider_key": "interaction_record_evidence",
  "object_type": "conversation_transcript",
  "claim_type": "decision_rationale",
  "source_ref": "transcript:7",
  "payload": {"text": "Budget lands in Q3."},
  "observed_at": "2026-12-04T14:00:00Z",
  "idempotency_key": "transcript-7-r3"
}
```

`200`:

```json
{
  "submission_id": "…",
  "binding": {"binding_key": "call_transcript_intake", "version": "v1", "revision": 1},
  "provider_key": "interaction_record_evidence",
  "object_type": "conversation_transcript",
  "claim_type": "decision_rationale",
  "source_ref": "transcript:7",
  "payload_hash": "…",
  "idempotency_key": "transcript-7-r3",
  "observed_at": "2026-12-04T14:00:00+00:00",
  "canonical_refs": {
    "request_hash": "…",
    "revision_id": "…",
    "knowledge_object_id": "…",
    "candidate_id": "",
    "candidate_hash": "…",
    "evidence_hash": "…"
  },
  "activates_knowledge": false
}
```

`activates_knowledge` is `false` on every response and is meant to be read: intake
is recorded, it is not knowledge anyone can resolve. Acceptance is a separate
governed act owned by the registered acceptance authority.

Retrying with the same `idempotency_key` and the same content returns the recorded
result and delivers once. The same key with different content is `409
idempotency_conflict`. `observed_at` is not part of the content hash — a retry that
re-reads the clock is the reason the key exists — and the recorded value is what
the replay returns.

### 3. An administrator declares what the surface may read back

```http
POST /api/v1/knowledge-inputs/bindings/output/
Content-Type: application/json

{
  "key": "research_fact_read",
  "version": "v1",
  "surface_key": "brain_training",
  "output_kinds": ["accepted_fact", "grounded_brief", "typed_relationship"],
  "object_types": ["company_research", "contact_research"],
  "claim_types": ["research_context_fact"],
  "relationship_types": ["competes_with"],
  "grounding_provider_keys": ["research_record_evidence"]
}
```

The three governed kinds are `accepted_fact`, `grounded_brief` and
`typed_relationship`. Relationship predicates must be core Brain predicates
(`organization_knowledge.brain_ontology.CORE_PREDICATES`); a `tenant:` predicate
needs a declared core parent, which a binding has no place for, so it is refused
with the ontology's own message naming the parent.

### 4. The client reads accepted outputs

```http
GET /api/v1/knowledge-inputs/outputs/accepted_fact/?binding_key=research_fact_read
GET /api/v1/knowledge-inputs/outputs/grounded_brief/?binding_key=research_fact_read&brief_ref=…
GET /api/v1/knowledge-inputs/outputs/typed_relationship/?binding_key=research_fact_read&relationship_types=competes_with
```

Optional narrowing: `query`, `object_types`, `claim_types`, `relationship_types`
(comma-separated on the query string, or a repeated parameter), `brief_ref`,
`limit` (1–200). Unnarrowed means "everything the binding grants".

The response includes a `receipt` identifying the stored read, `scanned_count` and `scan_complete`. A false `scan_complete` means the result limit or a scan budget stopped the read before exhaustion. Grounded briefs require every cited source to resolve under the reader’s grants.

The answer is verified against the binding, not trusted: a row whose `claim_type`,
`object_type`, `relationship_type` or `grounding_provider_keys` reaches outside the
binding is refused (`422 outside_binding`) rather than filtered in silence. An
answer this boundary did not ask for means the reader ignored the allow-lists, and
a silently narrowed answer is how a client believes it read everything.

### 5. List, revoke

```http
GET  /api/v1/knowledge-inputs/bindings/
POST /api/v1/knowledge-inputs/bindings/input/revoke/   {"binding_key": …, "reason": …}
POST /api/v1/knowledge-inputs/bindings/output/revoke/  {"binding_key": …, "reason": …}
```

Revocation appends a revision; it never deletes the declaration. Revoking twice
returns the first revocation.

---

## Error contract

| HTTP | `error.code` | Meaning |
| --- | --- | --- |
| 400 | `invalid_declaration` | the declaration is not admissible; the message names the field and the offending value |
| 400 | `invalid_request` | the body or query is not the declared shape (including an undeclared field) |
| 403 | `forbidden` | no membership role in this organization, or not an administrator for a declaration |
| 404 | `binding_not_declared` | no binding of that kind and key exists in this organization |
| 409 | `binding_revoked` | the newest decision revoked it |
| 409 | `idempotency_conflict` | the key is held by a submission with different content |
| 422 | `store_refused` / `unsupported_object_type` | the store refused the supplied input or its type |
| 422 | `outside_binding` | admissible in general, outside this organization's binding |
| 503 | `intake_unavailable` | the Organization Knowledge ports are not wired on this server; nothing was written |

Every refusal body is `{"error": {"code": …, "message": …}}`.

---

## Storage interfaces

Organization Knowledge registers these interfaces during startup through `register_knowledge_input_ports()`.

```python
from knowledge_inputs.ports import (
    register_intake_delivery, register_output_reader, register_outcome_observer,
)
```

`register_intake_delivery(deliver)` — `deliver(envelope) -> result`. The envelope
carries exactly: `organization_id`, `binding{key,version}`, `surface_key`,
`provider_key`, `object_type`, `claim_type`, `source_ref`, `payload`,
`payload_hash`, `observed_at`, `idempotency_key`, `submitted_by`, `request_id`.
`result` must carry `revision_id`; `knowledge_object_id`, `candidate_id`,
`candidate_hash` and `evidence_hash` are recorded when present. A result without
`revision_id` is refused as unwired.

`register_output_reader(kind, read)` — one per governed kind; `read(request) ->
{"rows": [...]}`. The request carries `organization_id`, `kind`,
`binding{binding_key,surface_key,version,revision}`, `query`, `object_types`,
`claim_types`, `relationship_types`, `grounding_provider_keys`, `brief_ref`,
`limit`, `requested_by`, `request_id`. A row for `grounded_brief` carries
`grounding_provider_keys`; a `typed_relationship` row carries
`relationship_type`.

`register_outcome_observer(observer_key, observe)` — for the registered outcome
contracts `integration_sync_outcome` and `research_run_outcome`. Recording an
outcome never activates knowledge.

## Deployment

Binah mounts this app at `/api/v1/knowledge-inputs/`. Its initial migration creates the two binding tables and event ledger. The workspace policy migration requires a matching organization bind for reads and writes on all three tables.

---

## Running this app's suite

```sh
cd backend
PYTHONPATH=. DJANGO_SETTINGS_MODULE=knowledge_inputs.tests.binah_test_settings \
    django-admin test knowledge_inputs -v 2
```

The interpreter needs this build's pinned Django (5.2.x: `CheckConstraint` gained
`condition=` in 5.1). Set `BINAH_TEST_DB` to a PostgreSQL URL to run the same suite
against Postgres; `BINAH_TEST_RLS=1` turns on the RLS bind.

## Deliberate limits

* **Only core relationship predicates** can be declared. Tenant predicates need a
  parent, and the binding contract carries none. Widening that is a contract
  change, not a per-tenant value.
* **`aria_action_outcome_evidence` is not contributed here.** Organization
  Knowledge labels it on its Sources read, and it belongs to the surface that
  publishes governed action outcomes, not to this boundary.
* **No health reader or recovery handler** for `interaction_record_evidence`: the
  source attached them to a domain module this build does not carry, and inventing
  them is exactly the fabricated-wiring this app refuses to do.
* **`contact_research` is declared by the research provider but is not in
  `organization_knowledge.object_types.DECLARED_OBJECT_TYPES`** — in this build OR
  in the source it was extracted from. A store that gates writes with
  `require_object_type` therefore refuses a contact-level research submission by
  name unless the organization has declared that label (Level 2). Preserved exactly
  as the source declares it, and reported here rather than "fixed" by dropping an
  object type the provider genuinely publishes.
