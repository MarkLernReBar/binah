"""Test support: run a block as a database role the RLS policies apply to.

PostgreSQL exempts a table's OWNER from its own policies unless ``FORCE ROW
LEVEL SECURITY`` is set, and Django creates tables as the connecting role. On a
default test database (``postgres``, a superuser and the owner) EVERY policy
assertion passes vacuously whatever the GUC holds.

So the technique is ``SET ROLE`` to a freshly created ``NOLOGIN`` role that owns
nothing and carries no ``BYPASSRLS``, and then ASSERT the role really is a
non-owner -- a role that silently carried ``SUPERUSER`` would make every arm
below it green and meaningless.

This lives in ``tenancy/tests`` rather than the production package: it is test
support, and nothing in the application may call it.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator, Sequence

from django.db import DEFAULT_DB_ALIAS, connections

_DROP_OWNED_SQL = 'DROP OWNED BY "{role}"'
_DROP_ROLE_SQL = 'DROP ROLE IF EXISTS "{role}"'


def _drop_probe_role(cursor, role: str) -> None:
    """Drop ``role`` if it exists, revoking its privileges first.

    Self-conditional, so it is safe both as a pre-clean of a crashed run's
    leftovers and as the final teardown. ``DROP OWNED BY`` has no ``IF EXISTS``
    form and raises for an unknown role, so existence is checked first.
    """

    cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [role])
    if cursor.fetchone() is None:
        return
    cursor.execute(_DROP_OWNED_SQL.format(role=role))
    cursor.execute(_DROP_ROLE_SQL.format(role=role))


@contextmanager
def non_owner_role(
    *,
    role: str,
    grants: Sequence[tuple[str, str]],
    using: str = DEFAULT_DB_ALIAS,
) -> Iterator[None]:
    """Assume ``role`` for the block, then release and drop it.

    ``grants`` are ``(privileges, table)`` pairs granted verbatim. Pass exactly
    what the arms inside need -- never a wider set, because a probe that can read
    more than the arm under test is not measuring the arm.
    """

    connection = connections[using]
    quoted = connection.ops.quote_name(role)
    try:
        with connection.cursor() as cursor:
            _drop_probe_role(cursor, role)
            cursor.execute(f"CREATE ROLE {quoted} NOLOGIN NOSUPERUSER NOBYPASSRLS")
            cursor.execute(f"GRANT USAGE ON SCHEMA public TO {quoted}")
            for privileges, table in grants:
                cursor.execute(
                    f"GRANT {privileges} ON {connection.ops.quote_name(table)} TO {quoted}"
                )
            cursor.execute(f"SET ROLE {quoted}")
            # THE NON-OWNER GUARANTEE IS ASSERTED, NOT ASSUMED.
            cursor.execute(
                "SELECT current_user, rolsuper, rolbypassrls "
                "FROM pg_roles WHERE rolname = current_user"
            )
            observed = cursor.fetchone()
            if observed != (role, False, False):
                raise AssertionError(
                    f"the probe role is not a non-owner: expected "
                    f"{(role, False, False)!r}, observed {observed!r}. Under "
                    "SUPERUSER or BYPASSRLS the policies do not apply, so every "
                    "assertion under this manager would pass vacuously."
                )
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("RESET ROLE")
            _drop_probe_role(cursor, role)
