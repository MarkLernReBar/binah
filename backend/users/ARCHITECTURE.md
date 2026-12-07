# Identity and tenancy core (standalone Binah)

Scope: `backend/core`, `backend/tenancy`, `backend/users`. Everything below is
what the parent integration thread needs to wire this into the product without
reading the code twice.

## App configuration

```python
INSTALLED_APPS = [
    # ... django.contrib.auth, contenttypes, sessions, rest_framework
    "core",
    "tenancy",   # must be present: its ready() registers the scoped managers
    "users",
]
```

`tenancy` and `users` order does not matter — Django imports every app's models
before any `AppConfig.ready()` runs, which is what
`tenancy.scoping.register_organization_scoped_managers()` needs.

## Middleware (the order is the contract)

```python
MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "tenancy.middleware.TenantContextMiddleware",
    "users.middleware.UserActivityMiddleware",
]
```

* `SessionMiddleware` before authentication: `AuthenticationMiddleware` reads the
  session.
* `AuthenticationMiddleware` before `TenantContextMiddleware`: the tenant
  middleware reads `request.user`.
* `TenantContextMiddleware` before `UserActivityMiddleware`: the activity touch
  reads `request.organization`, and must run inside the tenant bind.

Dotted paths, exact:

| Purpose | Path |
| --- | --- |
| Tenancy bind + fail-closed pin | `tenancy.middleware.TenantContextMiddleware` |
| Last-activity touch | `users.middleware.UserActivityMiddleware` |

`TenantContextMiddleware` is a plain callable (not `MiddlewareMixin`) because it
must hold one `transaction.atomic()` across the view. It implements
`process_exception` (auto-wired by Django) and calls its own `process_request`
explicitly.

## URL mounting

```python
path("api/v1/auth/", include("users.urls")),
```

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| POST | `login/` | anonymous | email + password → session cookie |
| POST | `logout/` | anonymous | flush session (idempotent) |
| GET | `session/` | anonymous | `{"authenticated": bool}`, always 200 |
| GET | `organizations/<uuid>/` | member | the request organization only |
| GET | `profiles/` | member | organization directory |
| GET | `profiles/<uuid>/` | member | one profile |
| PATCH/PUT | `profiles/<uuid>/` | self only | phone, avatar, timezone, settings |

There is no `DELETE` on profiles and no endpoint that accepts a role or an
organization as input.

## Post-authentication request contract

After `TenantContextMiddleware` runs, every view sees:

| Attribute | Type | Meaning |
| --- | --- | --- |
| `request.user` | `auth.User` | Django principal; `is_authenticated` true on the session arm |
| `request.organization` | `users.Organization \| None` | the ONE organization this request acts for |
| `request.membership` | `users.Membership \| None` | the newest ACTIVE membership for `(organization, user)` |
| `request.session_principal` | `SessionPrincipal \| None` | session-arm only: `.organization`, `.org_id`, `.amr` |
| ambient | `tenancy.context.get_current_organization_id()` | same organization id, process-local |

Two arms, discriminated by the presence of the session `org_id` claim:

**Session arm.** `org_id` must resolve to an ACTIVE organization, the actor's
profile must be active and name that same organization, and an ACTIVE membership
must exist. Any failure → 401 `{"code": "tenant_pin_failed", "reason": <token>,
"detail": <sentence>}`, the session is flushed, and no organization context is
set. Reason tokens: `unauthenticated_session`, `unknown_organization`,
`non_routable`, `org_unresolved`, `org_mismatch`, `membership_revoked`.

**Profile arm** (authenticated, no session claim — `force_login`,
`APIRequestFactory`, service calls). `request.organization` comes from
`user.profile.organization`. No claim to contradict, so no fail-closed refusal; a
user with no profile gets `None` and every permission class denies.

## Permissions (`users.permissions`)

| Class | Rule |
| --- | --- |
| `IsOrganizationMember` | request organization + a resolved role; a `viewer` may not write |
| `IsOrganizationMemberViewerWriteExempt` | same, viewer-write refusal removed (audited exemptions only) |
| `IsOrganizationAdmin` | resolved role in `TENANT_ADMIN_ROLES` (`admin`, `superadmin`) |
| `IsSameOrganization` | object-level: the object belongs to the request organization |
| `IsOwnProfileForWrites` | object-level: reads open to the org, writes self-only, DELETE always refused |

`effective_request_organization(request)` is the single resolver the classes use:
`request.organization` when set, else `user.profile.organization`.

## Role authority

`users.access_roles.resolve_actor_platform_role(actor=, organization=)`:

* `Membership.role` is the ONLY authority. No active row → `None` → deny.
* `UserProfile.role` is a mirror, written alongside the authority, never read as
  one.
* Django `is_superuser` confers no platform role.
* The profile's organization must equal the requested organization.

`resolve_actor_platform_roles(profiles=[...])` is the bulk form: one query,
keyed by profile pk, every profile present in the result (deny is an explicit
`None`). A MULTI-organization call must be partitioned by the caller; the
resolver binds only a single organization.

## Settings

Required:

```python
INSTALLED_APPS += ["core", "tenancy", "users"]     # as above
ROOT_URLCONF = "<project>.urls"                     # incl. users.urls
MIDDLEWARE = [...]                                  # as above
AUTH_USER_MODEL = "auth.User"                       # Django's user; do NOT swap
ROOT/DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
```

Feature flags (both default `False` and are inert that way):

```python
TENANT_RLS_ENABLED = False              # app.org_id bind + request-level atomic
TENANT_SCOPED_MANAGERS_ENABLED = False  # context-scoped `objects` managers
```

Behavioural notes:

* `TENANT_RLS_ENABLED` off → `bind_organization_session()` returns `True` without
  a statement, no request atomic is opened, and migrations still enable RLS
  (which is inert while the connecting role owns the tables). Turning it on
  requires the request path to bind before any tenant read, which this
  middleware does.
* `TENANT_SCOPED_MANAGERS_ENABLED` on → `Model.objects` filters to the ambient
  organization and returns `.none()` with none bound; `Model.all_objects` is the
  unscoped manager and is also Django's `default_manager`, so reverse descriptors
  (`user.profile`, `organization.members`) keep working unbound.
* `SESSION_ENGINE`: any Django backend works. `cached_db` or `db` is expected;
  the session carries `org_id` and `amr`, and `_auth_user_id` comes from Django.

Recommended (security posture, not required to boot):

```python
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = True            # HTTPS only
CSRF_COOKIE_HTTPONLY = False            # the SPA must echo the token
CSRF_TRUSTED_ORIGINS = ["https://<origin>"]
PASSWORD_HASHERS = ["django.contrib.auth.hashers.PBKDF2PasswordHasher"]
REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"] = [
    "rest_framework.authentication.SessionAuthentication",
]
```

## Postgres

Migrations: `users.0001_initial` (three tables) then
`tenancy.0001_enable_organization_rls` (ENABLE RLS + `<table>_tenant_isolation`
policy on `users_userprofile` and `users_membership`).

The policy is ADVISORY: rows are scoped to `current_setting('app.org_id', true)`
when set, and all rows are visible when it is NULL or empty. That is deliberate —
sign-in must read a profile before any organization is known. Enforcement is real
inside any request the middleware bounds, and its blind spot is named in
`tenancy/rls.py`: PostgreSQL exempts a table's OWNER from its own policies unless
`FORCE ROW LEVEL SECURITY` is set, so a deployment that connects as the owner
gets the bind without the enforcement.

Adding another organization-scoped table: ship your own migration and call
`tenancy.rls.build_enable_rls_sql(table_name)`.

## RLS primitives (`tenancy.rls`)

| Name | Contract |
| --- | --- |
| `bind_organization_session(org_id, *, using=)` | the ONLY `app.org_id` writer; returns `False` when the write failed |
| `clear_organization_session(*, using=)` | writes an empty GUC |
| `organization_bind_is_live(connection)` / `organization_bind_value(connection)` | is this connection bound right now, and to whom (issues no SQL) |
| `announce_organization_bind(connection=, value=)` | record a GUC write a raw writer already made; pass the RETURNED scope, `None` if it returned no row |
| `bind_organization_migration_session(org_id, *, using=)` | unconditional bind for data migrations writing FORCE-RLS tables |
| `tenant_database_unit(org_id, *, using=)` | one short fail-closed unit; clears the ambient org on exit |
| `tenant_database_unit_if_unbound(org_id, *, using=)` | passthrough on a matching LIVE bind, refuse a conflicting one, else open a unit and restore what it found |
| `build_enable_rls_sql` / `build_disable_rls_sql` / `iter_organization_scoped_tables` | DDL builders and the table universe |
| `policy_predicate_is_fail_open(*expressions)` | drift guard: does an unset `app.org_id` still admit rows |
| `is_rls_txn_exempt_path(path)` | documented streaming-route suffix contract |

`tenant_database_unit(_if_unbound)` decide their leg from the CONNECTION
(`organization_bind_is_live`), never from the ambient contextvar: the middleware
sets the var before the transaction that writes the GUC, so a matching var is
not proof of a bind.

## CSRF on session-authenticated writes

DRF's `SessionAuthentication` enforces CSRF on unsafe methods. Sign-in issues the
`csrftoken` cookie (the view calls `get_token`), and the SPA must echo it as
`X-CSRFToken` on every `POST`/`PATCH`/`PUT`/`DELETE`, including **logout**.
Sign-in itself is exempt because there is no session to protect yet. Verified on
the wire: `POST /logout/` without the header answers `403 CSRF Failed: CSRF token
missing.`; with it, `200 {"authenticated": false}`.

## Bootstrap

```bash
django-admin bootstrap_workspace \
  --org-name "Acme" --org-slug "acme" \
  --email admin@acme.test --role admin
# password: interactive prompt, or BINAH_BOOTSTRAP_PASSWORD for scripted runs
```

Writes organization (no RLS, no organization column), then account, profile and
membership inside `organization_bound(org.id)`. Idempotent per leg; refuses to
re-point an existing profile into another tenant; refuses an off-vocabulary role;
refuses an account that already has a usable password unless `--reset-password`.
It prints `BOOTSTRAP_*` machine lines and never echoes the password.

## Verification

```bash
cd backend
export DJANGO_SETTINGS_MODULE=users.tests.binah_test_settings
export PYTHONPATH=$PWD
django-admin test users tenancy -v 2                          # SQLite arms
BINAH_TEST_DB=postgresql://user:pass@127.0.0.1:5432/db \
  BINAH_TEST_SCOPED=1 BINAH_TEST_RLS=1 \
  django-admin test users tenancy -v 2                        # + Postgres/RLS arms
```

The RLS arms run as a non-owner probe role (`tenancy/tests/support.py`), because
the default test connection is the table owner and would make every policy
assertion vacuous.

## Deliberate omissions (and why)

* **No Cognito / IdP, no `Membership.cognito_sub` / `mfa_enrolled`** — this build
  authenticates with a Django password over a session cookie. A future IdP
  re-adds those columns to `Membership` rather than creating a second role store.
* **No host→tenant resolution or pin** — one origin, so there is no host to
  disagree with the session claim. The session claim is verified against the
  account instead.
* **No deferred principal bind** (`bind_authenticated_principal`) — every
  authenticator in this build runs behind `AuthenticationMiddleware`, so the
  organization is known before dispatch. A token authenticator that resolves a
  principal at view dispatch needs that seam reintroduced.
* **No tenant database routing** — one shared Postgres with RLS.
  `tenancy.connection_manager.current_tenant_db_alias()` is the seam every call
  site already uses, so routing arrives there and no call site changes.
* **No CRM/time-zone sync columns, SSO/AI-settings tables, `RoleEntitlement`** —
  out of the tenancy/identity core.
* **RLS policy is advisory, not fail-closed** — a fail-closed predicate requires
  every unbound read on every path to be proven first (the source spent several
  migrations getting there); the login path is exactly the read that breaks.
