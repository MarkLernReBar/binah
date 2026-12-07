"""The constant-cost library guard: one row, bumped by database triggers.

The wiki catalog proves a read saw a still library by comparing a fingerprint
taken before the work with one taken after it. That fingerprint used to be an
MD5 aggregate over nineteen whole tables, once per table per check, so one
catalog answer paid 19 aggregates twice and the cost grew with the corpus (a
four-claim page measured 26.3 s on staging).

The library's state is now summarised by :class:`KnowledgeLibraryVersion`:
``(organization_id, version, next_deadline)``. A trigger on every guarded table
increments ``version`` on INSERT, UPDATE and DELETE, resolving the organization
from the row itself, so no writer can forget to bump it. Reading the version is
one primary-key lookup.

Two properties the triggers alone cannot carry are handled here:

* **Monotonicity.** ``version`` is a ``bigint`` incremented inside the trigger,
  under the row lock the trigger takes first. Concurrent writers for one
  organization serialize on that row, so the value never repeats or regresses.
* **Time-only change.** ``valid_until`` and ``retention_until`` can pass with no
  write at all. ``next_deadline`` holds the earliest future deadline. An INSERT
  into one of those two tables can only LOWER that value, so it stores
  ``LEAST(stored, incoming)`` in the same statement as the version bump; UPDATE
  and DELETE recompute it, because they can raise it. A reader that finds the
  deadline has passed rolls the row forward once: it bumps the version and
  stores the next future deadline. Every crossing is therefore a version
  difference, exactly as the old aggregate's ``currently_valid`` columns changed
  at each one. The hot path (no deadline passed) is still a single read.

Every DDL statement here is idempotent and mirrors migration 0022. The migration
is the authority for a migrated database; this installer exists because the
pull-request lane builds its schema from the models (``--no-migrations``), which
never runs that migration, so the functions, triggers and policies have to be
installed by ``post_migrate`` there. Creating only what is missing keeps the
ordinary deploy path from taking heavy locks on nineteen live tables.
"""

from __future__ import annotations

import logging
from typing import Final

from django.db import connections, transaction

from .models import (
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRelationship,
    AcceptedKnowledgeRetraction,
    AcceptedKnowledgeRevision,
    BrainClaim,
    BrainPage,
    BrainPageRevision,
    Brief,
    KnowledgeAccessPolicy,
    KnowledgeCandidate,
    KnowledgeCandidateInput,
    KnowledgeEvidence,
    KnowledgeLibraryVersion,
    KnowledgeObject,
    KnowledgeRevision,
    KnowledgeTombstone,
    Playbook,
    PlaybookSlot,
    PlaybookSourceBinding,
)

logger = logging.getLogger(__name__)

#: The models the catalog fingerprint covers. The field lists live beside the
#: fingerprint in ``_wiki_catalog_sources.GUARD_FIELDS``; a test pins the two
#: tuples together so a new guarded table cannot be added to one and not the other.
LIBRARY_GUARD_MODELS: Final = (
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRevision,
    KnowledgeObject,
    KnowledgeRevision,
    KnowledgeCandidate,
    KnowledgeEvidence,
    KnowledgeAccessPolicy,
    KnowledgeCandidateInput,
    KnowledgeTombstone,
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeRetraction,
    AcceptedKnowledgeRelationship,
    BrainPage,
    BrainClaim,
    BrainPageRevision,
    Playbook,
    PlaybookSlot,
    PlaybookSourceBinding,
    Brief,
)

LIBRARY_GUARD_TABLES: Final = tuple(
    model._meta.db_table for model in LIBRARY_GUARD_MODELS
)
VERSION_TABLE: Final = KnowledgeLibraryVersion._meta.db_table
VERSION_POLICY: Final = f"{VERSION_TABLE}_strict_tenant_isolation"
TRIGGER_NAME: Final = "ok_library_version_bump"
BUMP_FUNCTION: Final = "organization_knowledge_bump_library_version"

#: The two guarded tables whose rows carry a deadline. Only their triggers
#: recompute ``next_deadline``; every other guarded table just bumps the version.
TIME_BEARING_TABLES: Final = (
    AcceptedKnowledgeRevision._meta.db_table,
    KnowledgeObject._meta.db_table,
)

#: ``FORCE`` matches the nineteen guarded tables (organization_knowledge.0002 and
#: .0018): the application connects as the owner, and FORCE is what keeps the
#: policy in front of it. Used only when the guarded tables are themselves forced
#: (the migrated schema); a model-built test schema has no data policies at all,
#: and the version table mirrors that instead of refusing every write.
VERSION_POLICY_SQL: Final = f"""
ALTER TABLE "{VERSION_TABLE}" ENABLE ROW LEVEL SECURITY;
ALTER TABLE "{VERSION_TABLE}" FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{VERSION_POLICY}" ON "{VERSION_TABLE}";
CREATE POLICY "{VERSION_POLICY}" ON "{VERSION_TABLE}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
"""

BUMP_FUNCTION_SQL: Final = f"""
CREATE OR REPLACE FUNCTION organization_knowledge_bump_library_version()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
DECLARE
  target_organization uuid;
  incoming_deadline timestamptz;
BEGIN
  IF TG_OP = 'DELETE' THEN
    target_organization := OLD.organization_id;
  ELSE
    target_organization := NEW.organization_id;
  END IF;
  IF target_organization IS NULL THEN
    RAISE EXCEPTION 'library version bump: % row carries no organization_id',
      TG_TABLE_NAME USING ERRCODE = '23502';
  END IF;

  -- ``incoming_deadline`` is non-NULL only for an INSERT into a time-bearing
  -- table whose own deadline is still in the future. That is the one operation
  -- that can lower the stored earliest deadline, so it needs no scan: the new
  -- value is LEAST(stored, incoming). Recompute is reserved for UPDATE and
  -- DELETE on those two tables, where the earliest deadline can rise.
  IF TG_OP = 'INSERT' AND TG_TABLE_NAME = 'organization_knowledge_acceptedknowledgerevision' THEN
    incoming_deadline := CASE
      WHEN NEW.valid_until > statement_timestamp() THEN NEW.valid_until
    END;
  ELSIF TG_OP = 'INSERT' AND TG_TABLE_NAME = 'organization_knowledge_knowledgeobject' THEN
    incoming_deadline := CASE
      WHEN NEW.retention_until > statement_timestamp() THEN NEW.retention_until
    END;
  END IF;

  IF incoming_deadline IS NOT NULL THEN
    -- One statement: create the row on the organization's first guarded write,
    -- or take its lock and increment. Concurrent writers for one organization
    -- serialize on this row, so the bigint can neither repeat nor regress.
    INSERT INTO "organization_knowledge_knowledgelibraryversion" (organization_id, version, next_deadline, updated_at)
    VALUES (target_organization, 1, incoming_deadline, statement_timestamp())
    ON CONFLICT (organization_id) DO UPDATE
       SET version = "organization_knowledge_knowledgelibraryversion".version + 1,
           next_deadline = LEAST(
             "organization_knowledge_knowledgelibraryversion".next_deadline, EXCLUDED.next_deadline
           ),
           updated_at = statement_timestamp();
  ELSIF TG_OP IN ('UPDATE', 'DELETE')
        AND TG_TABLE_NAME IN ('organization_knowledge_acceptedknowledgerevision', 'organization_knowledge_knowledgeobject') THEN
    -- The earliest future deadline may have risen, so it is recomputed. The
    -- index on (organization, valid_until) keeps each min() a bounded probe.
    INSERT INTO "organization_knowledge_knowledgelibraryversion" (organization_id, version, updated_at)
    VALUES (target_organization, 1, statement_timestamp())
    ON CONFLICT (organization_id) DO UPDATE
       SET version = "organization_knowledge_knowledgelibraryversion".version + 1,
           next_deadline = (
             SELECT min(deadline)
               FROM (
                 SELECT min(valid_until) AS deadline
                   FROM "organization_knowledge_acceptedknowledgerevision"
                  WHERE organization_id = target_organization
                    AND valid_until > statement_timestamp()
                 UNION ALL
                 SELECT min(retention_until)
                   FROM "organization_knowledge_knowledgeobject"
                  WHERE organization_id = target_organization
                    AND retention_until > statement_timestamp()
               ) AS deadlines
           ),
           updated_at = statement_timestamp();
  ELSE
    INSERT INTO "organization_knowledge_knowledgelibraryversion" (organization_id, version, updated_at)
    VALUES (target_organization, 1, statement_timestamp())
    ON CONFLICT (organization_id) DO UPDATE
       SET version = "organization_knowledge_knowledgelibraryversion".version + 1,
           updated_at = statement_timestamp();
  END IF;
  RETURN NULL;
END;
$function$;
"""

_DEADLINE_SELECT: Final = f"""
       (
         SELECT min(deadline)
           FROM (
             SELECT min(valid_until) AS deadline
               FROM "{TIME_BEARING_TABLES[0]}"
              WHERE organization_id = %s
                AND valid_until > statement_timestamp()
             UNION ALL
             SELECT min(retention_until)
               FROM "{TIME_BEARING_TABLES[1]}"
              WHERE organization_id = %s
                AND retention_until > statement_timestamp()
           ) AS deadlines
       )
"""

BACKFILL_SQL: Final = f"""
INSERT INTO "{VERSION_TABLE}" (organization_id, version, next_deadline, updated_at)
SELECT %s::uuid, 1, {_DEADLINE_SELECT}, statement_timestamp()
ON CONFLICT (organization_id) DO NOTHING
"""


def _existing_tables(connection) -> set[str]:
    return set(connection.introspection.table_names())


def _data_tables_are_forced(connection) -> bool:
    """Whether the guarded tables carry ENABLE + FORCE RLS (the migrated schema)."""

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT coalesce(bool_and(c.relrowsecurity AND c.relforcerowsecurity), false)
              FROM pg_class c
             WHERE c.relnamespace = current_schema()::regnamespace
               AND c.relname = ANY(%s)
            """,
            [list(LIBRARY_GUARD_TABLES)],
        )
        return bool(cursor.fetchone()[0])


def installed_trigger_tables(connection) -> frozenset[str]:
    """The guard tables that currently carry an enabled bump trigger."""

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT DISTINCT c.relname
              FROM pg_trigger t
              JOIN pg_class c ON c.oid = t.tgrelid
             WHERE NOT t.tgisinternal
               AND t.tgname = %s
               AND t.tgenabled <> 'D'
               AND c.relnamespace = current_schema()::regnamespace
               AND c.relname = ANY(%s)
            """,
            [TRIGGER_NAME, list(LIBRARY_GUARD_TABLES)],
        )
        return frozenset(row[0] for row in cursor.fetchall())


def install_library_guard(using: str = "default") -> bool:
    """Install the version trigger, its policy, and missing version rows.

    Returns ``False`` when the database cannot carry the guard (not PostgreSQL,
    or the schema is not migrated yet). The fingerprint itself never falls back
    on a missing guard: it refuses the read instead.
    """

    connection = connections[using]
    if connection.vendor != "postgresql":
        return False
    tables = _existing_tables(connection)
    if VERSION_TABLE not in tables or "users_organization" not in tables:
        return False

    with connection.cursor() as cursor:
        cursor.execute(BUMP_FUNCTION_SQL)
        if _data_tables_are_forced(connection):
            cursor.execute(VERSION_POLICY_SQL)
        else:
            # Model-built schema: the guarded tables carry no policy, so the
            # version row must not be the one table that rejects a write.
            cursor.execute(
                f'ALTER TABLE "{VERSION_TABLE}" NO FORCE ROW LEVEL SECURITY'
            )
            cursor.execute(
                f'ALTER TABLE "{VERSION_TABLE}" DISABLE ROW LEVEL SECURITY'
            )
            cursor.execute(
                f'DROP POLICY IF EXISTS "{VERSION_POLICY}" ON "{VERSION_TABLE}"'
            )

    installed = installed_trigger_tables(connection)
    for table in LIBRARY_GUARD_TABLES:
        if table in installed:
            continue
        with connection.cursor() as cursor:
            cursor.execute(f'DROP TRIGGER IF EXISTS "{TRIGGER_NAME}" ON "{table}"')
            cursor.execute(
                f'CREATE TRIGGER "{TRIGGER_NAME}"'
                f' AFTER INSERT OR UPDATE OR DELETE ON "{table}"'
                f" FOR EACH ROW EXECUTE FUNCTION {BUMP_FUNCTION}()"
            )

    _backfill_library_versions(using)
    return True


def _backfill_library_versions(using: str) -> None:
    """Give every existing organization a version row, one transaction each.

    Backfill runs under the same forced policy as the data, so each organization
    is bound before its row is written. The bind goes through
    ``tenancy.rls.bind_organization_migration_session`` -- the module that owns
    every ``app.org_id`` write, and this call is the data-migration shape it
    publishes. Each organization gets its own transaction, so the
    transaction-scoped bind is released at that transaction's end instead of
    leaking to the next organization; a backfill of N organizations therefore
    never holds more than one bind.
    """

    from tenancy.rls import bind_organization_migration_session

    connection = connections[using]
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM users_organization ORDER BY id")
        organization_ids = [row[0] for row in cursor.fetchall()]
    for organization_id in organization_ids:
        with transaction.atomic(using=using):
            if not bind_organization_migration_session(str(organization_id), using=using):
                # Fail loudly: a backfill that silently skipped this organization
                # would leave a non-empty library with no version row, which every
                # later catalog read refuses.
                raise RuntimeError(
                    "library version backfill refused the organization bind for "
                    f"{organization_id} on {using}"
                )
            with connection.cursor() as cursor:
                cursor.execute(
                    BACKFILL_SQL,
                    [organization_id, organization_id, organization_id],
                )


def post_migrate_install(sender, using: str = "default", **kwargs) -> None:
    """``post_migrate`` receiver: model-built database schemas get the guard."""

    if not install_library_guard(using):
        logger.debug("library version guard skipped on %s (schema not ready)", using)
