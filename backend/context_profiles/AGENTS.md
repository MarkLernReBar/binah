# Module: Context Profiles (`backend/context_profiles/`)

**Product name:** Context Profiles. **Backend graph model:** Context Graph.

Extracted from the source tree's `backend/context_profiles/` at the pinned
commit, preserving its behaviour rather than re-deriving it. Where this tree's
composition forced a difference, the difference is listed under **Deviations**
with the reason; nothing else was rewritten.

## Purpose

Org-scoped GTM/context profiles and `AgentContextPack` compilation for agent
runs. One profile is the closed, versioned contract an engine or surface reads:
which knowledge it may use (dimension lens), which sources are eligible /
required / suppressed, how contradictions are handled, and the launch
requirements that must be satisfied before the profile may drive a run.

## Module boundary

- **Model/API:** `ContextProfile`, serializers, views, admin gate, and migrations.
- **API route:** `/api/v1/context-profiles/` only. There is no
  `/api/v1/ai-learning/context-profiles/` alias; the source removed it and a
  test pins its absence.
- **Runtime selection:** `selectors.require_context_profile(...)` is the public
  fail-closed selector for default selection and explicit profile requests.
- **Launch contract:** `launch_contracts.parse_launch_contract` is the one
  gate-independent v2/v3 parser. `contract_version` advances when a
  runtime-significant field changes.
- **Lens:** `selectors.context_profile_selection_lens` compiles the
  server-trusted `context-profile-lens.v1` document; `organization_knowledge.py`
  publishes it to the Organization Knowledge boundary.
- **Synthesis:** `compilation.compile_agent_context_pack` is the read-only pack
  manifest, exported as `context_profiles.compile_agent_context_pack`.
- **Onboarding:** `provisioning.ensure_default_context_profile` (create-only) and
  the `create_context_profile` management command, including
  `--operation activate-platform-baseline` (`baseline_rollout`).

Mount it with one line in the project URLconf:

```python
path("api/v1/context-profiles/", include("context_profiles.urls")),
```

and list `"context_profiles"` in `INSTALLED_APPS`. `ContextProfilesConfig.ready`
binds the Organization Knowledge lens resolver **only when** that app is
composed; there is no second registry to fall back to.

## Non-negotiables

- Tenant-scoped queries only. `objects` is a scoped manager in this tree, so
  every read here goes through `getattr(Model, "all_objects", Model._base_manager)`
  with an explicit `organization=` predicate, inside `tenant_scope`'s bind where
  the read is tenant data. A scoped read on a worker or command path returns
  `.none()` and reads as "this tenant has no profiles" — a silent empty result,
  not an error.
- Never add customer-named fields or rules to the model or selector. The launch
  contract is generic and versioned.
- Runtime knowledge must come from the accepted-only, cited Organization
  Knowledge operational-context interface under the same organization and a
  server-issued scope.
- Do not collapse Context Profiles with tenant operational profiles.

## Launch policy and administrative writes

- The historical model default is v2 and stays v2. V3 adds an explicit authoring
  source list without weakening the operational required list.
- Operational resolution needs no run identity. Authoring uses a private
  immutable binding **and** an independently current validator, passed outside
  context dictionaries; neither a serialized pack nor a saved plan is authoring
  authority.
- Normal API, registered-admin and supported bootstrap writes use stored-plus-
  effective v3 admission. With authoring OFF, all stored-v3 updates/downgrades
  and new-v3 writes refuse atomically, including indirect default demotion.
  Readback remains available.
- Supported default writers take `provisioning.context_profile_write_unit`,
  which holds a namespaced transaction advisory mutex before any profile row
  lock. No provider or network wait belongs inside it.

## Deviations from the source, each with its reason

1. **Storage name.** `db_table` is Django's default
   (`context_profiles_contextprofile`), not `ai_learning_context_profile`. The
   source's literal was a v2 → v3 compatibility shim for a database where the
   table already existed; this tree has no such history.
2. **Migrations rebased.** `0001_initial` is a real `CreateModel` depending on
   `users.0001_initial` and the swappable auth user, not the source's
   state-only move off `ai_learning.0008_contextprofile`. `all_objects` is
   declared in that migration (this tree's composition records it there, as
   `users` does) rather than in a later `AlterModelManagers`. `0002`–`0006` carry
   the source's field and repair passes unchanged; on a fresh database their
   `RunPython` passes have no legacy population to act on.
3. **Tenant binding.** `tenant_scope.py` owns the read and write units for this module. They reuse a matching transaction bind and restore the caller’s scope on exit.
4. **ViewSet mixin.** `viewsets.py` ports
   `tenancy.viewsets.OrganizationScopedViewSetMixin`, which this tree does not
   carry.
5. **Admin gate split.** The admission rules live in `admin_gate.py` and the
   registration in `admin.py`, because the destination settings do not install
   `django.contrib.admin`: importing a module that decorates a model admin
   raises `LookupError: No installed app with label 'admin'`. The gate is
   therefore reviewable and testable; whether the door is mounted is a
   deployment question this app cannot answer.
6. **Capability registration.** The installed `command_center` registry exposes `agent_context_pack_compilation` through the same compiler used by the module API.
7. **`read_local_alpha_context_binding` not ported.** It read a local Alpha
   fixture (`binah-internal-test`, `seed_local_approval_fixture`, `dev_harness`,
   `ai_learning_*` table prefixes) — host-local proof scaffolding, not product
   behaviour.

## Standalone integration

- The `binah_workspace` PostgreSQL row policy requires a bound organization for profile reads and writes. See `binah/migrations/0001_workspace_policies.py`.
- The workspace’s `settings.brand_voice.words_to_avoid` supplies banned phrases. The active default profile supplies the word budget.
- **Regression tests that need absent slices** were not carried: the
  `ai_agents` context-pack renderer assertions, the `sequences.context_binding`
  pin assertions across baseline activation, and the `tenancy.testing` +
  `users.tests.factories` non-owner-role bind tests. Each asserts behaviour
  owned by another slice; re-point them when those slices land.
