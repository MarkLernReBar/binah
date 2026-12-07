"""Run a test body as a database role the RLS policies actually apply to.

WHY THIS EXISTS, AND WHY IT IS A MODULE RATHER THAN SIX COPIES
--------------------------------------------------------------

The ``cc_app`` cutover removes ``BYPASSRLS`` from the application role. To prove
a tenant bind survives that, a test must run as a role that OWNS NOTHING and
carries NO ``BYPASSRLS``, because PostgreSQL exempts a table's OWNER from its own
policies and ``tenancy/0004`` adds no ``FORCE`` (its docstring records both
facts). The ordinary test connection is ``postgres`` — a superuser and the owner
— so a test running on it cannot observe policy behaviour AT ALL. Every
assertion on it passes vacuously, whatever the GUC holds.

The technique is ``SET ROLE`` to a freshly created ``NOLOGIN`` role. It works,
and it landed 2026-09-21 (``5ca664c27``, ``50213cd52``). It then spread to six
test modules with THREE different role-name literals and NO shared home. Three
of those modules carried a byte-identical ten-line teardown block differing only
by the interpolated role name, and three more inlined the whole technique.

THE DUPLICATION WAS NOT COSMETIC, WHICH IS WHY THIS MODULE EXISTS. A full
session read this tree and wrote into a handoff that NO non-owner-role harness
existed — a false claim that would have sent the next session to build what was
already there six times over. The fix for a discoverability defect is one home
with a name that says what it is.

WHY A CONTEXT MANAGER AND NOT A PYTEST FIXTURE
----------------------------------------------

Measured, not preferred: no caller in scope uses ``scope=`` and none uses
``@pytest.fixture``. Every one of them assumes the role with a ``with`` block,
because the role is SESSION-scoped and must be released before the module's own
teardown runs. A fixture would impose a lifetime model the callers do not have
and cannot express. A context manager deduplicates without changing that model.

WHAT THIS MANAGER OWNS, AND WHAT IT DELIBERATELY DOES NOT
---------------------------------------------------------

OWNS, in this order: the optional policy-presence guard, the drop of any role a
crashed run left behind, ``CREATE ROLE``, ``GRANT USAGE ON SCHEMA public``, the
per-table grants, ``SET ROLE``, the non-owner attribute assertion, ``RESET ROLE``
and the final drop.

DOES NOT OWN, each for a recorded reason:

* The ``app.org_id`` write. It stays at every call site. This file lands in the
  section 3.5 production scan domain — ``singular_authority_scan_files`` covers
  ``backend/tenancy/testing/{__init__,task_bind_census,tripwire}.py`` and drops
  only ``tests``-named directories and ``test_*/conftest`` files — and
  ``rls_guc_violation_lines`` flags the literal GUC-write idiom. A new file with
  a hit has NO baseline row, so ``check_singular_authorities`` would fail the
  harness hard. Centralising the write here would also ADD a competing GUC
  writer to a surface that already has exactly one. Callers issue it themselves,
  inside files the scan cannot see.
* The policy lifecycle. One caller installs a permissive-plus-restrictive policy
  PAIR and restores ``relrowsecurity``; another drops the original policy and
  recreates it. Those blocks must run BEFORE ``SET ROLE`` and AFTER
  ``RESET ROLE``, so nesting them inside the body would run DDL as the probe
  role and fail. The manager yields control; the call site keeps its DDL.
* The module-specific fail-closed preflight. See ``require_policies`` below.

WHY IT READS THE ORDINARY CONNECTION AND NOT THE CONNECTION MANAGER
-------------------------------------------------------------------

``tenancy/connection_manager.py`` is the SOLE owner of the tenant-DB connect and
bind seam: it is the only sanctioned MUTATOR of ``connections.databases`` and the
only crafter of templated tenant DSNs. This module mutates neither. It reads
``connections[using]`` — the ordinary test connection — and issues role DDL
against it, which is a membership READ of the mapping and a session-level role
change, not an alias mutation. Routing it through the connection manager would
change which physical database the probe runs against and would put test-support
code on a production seam it has no business touching.

NO SKIP-ON-NON-POSTGRES FALLBACK. ``CREATE ROLE``, ``SET ROLE``, ``GRANT`` and
``pg_policies`` are PostgreSQL-only, so a non-Postgres run fails loudly. That is
deliberate and matches the strictest existing caller: a silent skip would report
a green suite for an arm that never ran, which is the exact failure mode this
technique exists to prevent.

THE NON-VACUITY CONTRACT, WHICH EVERY CALLER INHERITS
-----------------------------------------------------

THE ROLE ASSUMPTION IS THE MEASUREMENT, NOT THE SETUP. A caller that keeps its
assertions green after this manager stops assuming the role has measured nothing.
Every migration onto this helper must therefore be re-run with the role
assumption removed, and must go RED for the right reason. An arm that cannot
fail is not evidence.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from django.db import DEFAULT_DB_ALIAS, connections

#: One grant, as ``(privileges, table)`` — for example
#: ``("SELECT, UPDATE", "task_outbox_taskoutbox")``.
#:
#: THE PRIVILEGE STRING IS A PARAMETER BECAUSE A SELECT-ONLY LIST MEASURES THE
#: WRONG THING. Three callers grant more than ``SELECT``: ``SELECT, UPDATE`` in
#: two modules and ``SELECT, INSERT, UPDATE`` in a third, and one grants
#: ``SELECT, INSERT, UPDATE, DELETE`` across five tables. An RLS ``WITH CHECK``
#: refusal and a missing-table-privilege refusal SHARE SQLSTATE ``42501``, so a
#: manager that silently narrowed a caller to ``SELECT`` would leave the
#: affected arms GREEN while they measured a privilege error instead of a policy
#: refusal. The ambiguity is already recorded in this tree at
#: ``backend/tests/test_invariants.py:725-731``.
Grant = tuple[str, str]

#: One policy requirement, as ``(table, policy_name)``.
#:
#: THE POLICY NAME IS A PARAMETER, NOT A CONVENTION, because the convention is
#: not universal: ``tenancy/0001`` names each policy ``f"{table}_tenant_isolation"``
#: (``0001_enable_organization_rls.py:37``) while the research universe tables
#: use a ``_strict_tenant_isolation`` suffix
#: (``0006_research_universe_rls.py:15, :44``). A guard built on the 0001
#: convention RAISES on those two tables, so the module would error instead of
#: measuring. The comparison is done IN SQL, against ``pg_policies.policyname``,
#: so PostgreSQL's own 63-byte identifier truncation decides. A Python-side
#: comparison would raise for exactly the tables whose names are truncated —
#: ``research_tables_researchuniversesnapshot_strict_tenant_isolatio`` is the
#: tree's first 64-character case.
PolicyRequirement = tuple[str, str]

#: The explicit attribute list. ``NOBYPASSRLS`` is the one that matters: the
#: whole technique is VACUOUS under ``BYPASSRLS``, and ``NOSUPERUSER`` closes the
#: same hole from the other side, because a superuser bypasses row level
#: security outright. The remaining attributes are stated rather than inherited
#: so the role is fully described by its own DDL and not by a server default.
_CREATE_ROLE_SQL = (
    "CREATE ROLE {role} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
    "NOINHERIT NOREPLICATION NOBYPASSRLS"
)

#: The teardown, parameterised on the role name.
#:
#: A bare ``DROP ROLE`` fails when a crashed run left privileges behind, so the
#: privileges go first and the whole thing is conditional on the role existing.
#: ``quote_ident`` is PostgreSQL's own identifier quoting, so a role name needs
#: no Python-side quoting and cannot be injected. This replaces the byte-identical
#: ten-line block that three modules carried verbatim.
_DROP_PROBE_ROLE_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s) THEN
        EXECUTE 'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM ' || quote_ident(%s);
        EXECUTE 'REVOKE ALL ON SCHEMA public FROM ' || quote_ident(%s);
        EXECUTE 'DROP ROLE ' || quote_ident(%s);
    END IF;
END $$;
"""


def _drop_probe_role(cursor, role: str) -> None:
    """Drop ``role`` if it exists, revoking its privileges first.

    Self-conditional, so it is safe both as a pre-clean of a crashed run's
    leftovers and as the final teardown.
    """

    cursor.execute(_DROP_PROBE_ROLE_SQL, [role, role, role, role])


@contextmanager
def non_owner_role(
    *,
    role: str,
    grants: Sequence[Grant],
    require_policies: Sequence[PolicyRequirement] | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> Iterator[None]:
    """Assume ``role`` for the duration of the block, then drop it.

    ``role``
        The role name. KEPT PER CALL SITE OR UUID-SUFFIXED, deliberately: the
        distinct literals are crash isolation, not drift. A crashed run in one
        module cannot leave another module's role half-built.

    ``grants``
        ``(privileges, table)`` pairs, quoted and granted verbatim. Pass exactly
        what the arms under the manager need — never a narrower set.

    ``require_policies``
        Optional ``(table, policy_name)`` pairs asserted present in
        ``pg_policies`` before the role is created. PRESENCE ONLY, and that is
        the limit of what it may be used for: a module whose arm depends on the
        PREDICATE SHAPE must keep its own preflight at the call site, before it
        enters this manager. One caller asserts a policy exists on
        ``users_userprofile`` AND refuses a fail-open predicate through
        ``tenancy.rls.policy_predicate_is_fail_open``; a generic
        only-checks-a-policy-exists guard would make that arm vacuous. The
        manager runs after any such preflight and never replaces it.

    ``using``
        The connection alias to assume the role on. The DEFAULT alias, not a
        tenant alias — see the module docstring.
    """

    connection = connections[using]
    try:
        with connection.cursor() as cursor:
            for table, policy_name in require_policies or ():
                cursor.execute(
                    "SELECT 1 FROM pg_policies WHERE tablename = %s AND policyname = %s",
                    [table, policy_name],
                )
                if cursor.fetchone() is None:
                    raise AssertionError(
                        f"no policy {policy_name!r} on {table!r}: the RLS "
                        "migrations have not run, so every assertion under this "
                        "manager would pass vacuously."
                    )
            quoted_role = connection.ops.quote_name(role)
            # A crashed run may have left this role behind. Clear it first, or
            # CREATE ROLE raises and the module errors instead of measuring.
            _drop_probe_role(cursor, role)
            cursor.execute(_CREATE_ROLE_SQL.format(role=quoted_role))
            cursor.execute(f"GRANT USAGE ON SCHEMA public TO {quoted_role}")
            for privileges, table in grants:
                cursor.execute(
                    f"GRANT {privileges} ON {connection.ops.quote_name(table)} TO {quoted_role}"
                )
            cursor.execute(f"SET ROLE {quoted_role}")
            # THE NON-OWNER GUARANTEE IS ASSERTED, NOT ASSUMED. Three modules
            # create the role with an explicit attribute list and two assert the
            # pair themselves; this makes it unconditional, because a role that
            # carries BYPASSRLS or SUPERUSER makes every arm below it vacuous
            # while staying green.
            cursor.execute(
                "SELECT current_user, rolsuper, rolbypassrls "
                "FROM pg_roles WHERE rolname = current_user"
            )
            observed = cursor.fetchone()
            if observed != (role, False, False):
                raise AssertionError(
                    f"the probe role is not a non-owner: expected "
                    f"{(role, False, False)!r}, observed {observed!r}. Under "
                    "SUPERUSER or BYPASSRLS the RLS policies do not apply, so "
                    "every assertion under this manager would pass vacuously."
                )
        yield
    finally:
        # RESET ROLE runs even when the setup above raised before SET ROLE: on
        # a connection that never assumed the role it is a no-op, and on one
        # that did it is the only way back.
        with connection.cursor() as cursor:
            cursor.execute("RESET ROLE")
            _drop_probe_role(cursor, role)
