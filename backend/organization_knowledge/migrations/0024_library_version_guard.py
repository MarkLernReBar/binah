"""Additive: a per-organization library version maintained by database triggers.

The wiki catalog proved a library had not moved by MD5-aggregating nineteen
whole tables before and after every read (26.3 s for a four-claim page on
staging). This migration replaces that aggregate with one row per organization,
``organization_knowledge_knowledgelibraryversion``, and a trigger on each of the
nineteen guarded tables that increments it on INSERT, UPDATE and DELETE.

Additive only: a table, a supporting index, a function, nineteen triggers and a
backfill. Nothing is altered or dropped, and the existing ``physical_guard``
(server incarnation, database identity) is untouched.

Two details the triggers must get right, both encoded in the function:

* **Monotonic under concurrency.** The trigger creates the row if this is the
  organization's first guarded write, locks it ``FOR UPDATE``, then increments.
  Writers for one organization therefore serialize on that row and the bigint
  value can neither repeat nor regress.
* **Time-only change.** ``AcceptedKnowledgeRevision.valid_until`` and
  ``KnowledgeObject.retention_until`` can pass with no write at all. The trigger
  keeps ``next_deadline`` (the earliest deadline still in the future) current:
  an INSERT into either table can only lower it, so it stores
  ``LEAST(stored, incoming)`` without reading the table; an UPDATE or DELETE
  recomputes it, because it can rise. The reader treats the stored value passing
  as a library change, and the index below makes each recomputation a bounded
  probe rather than a scan -- which matters because the two time-bearing tables
  are the ones a bulk import writes thousands of rows into.

The version row is FORCE-RLS org-scoped with the same predicate as the data, and
the backfill binds ``app.org_id`` per organization for the same reason migration
0018's backfill does.

The DDL is duplicated deliberately in ``organization_knowledge/library_version``
so the model-built (``--no-migrations``) test schema can install it from
``post_migrate``. ``test_library_version_guard`` pins the two table sets
together.
"""

import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models

VERSION_TABLE = "organization_knowledge_knowledgelibraryversion"
VERSION_POLICY = f"{VERSION_TABLE}_strict_tenant_isolation"
TRIGGER_NAME = "ok_library_version_bump"
BUMP_FUNCTION = "organization_knowledge_bump_library_version"

#: Pinned at authoring time against the GUARD_FIELDS tuple. A guarded table added
#: later is a new migration, never an edit to this list.
GUARD_TABLES = (
    "organization_knowledge_acceptedknowledgeprojection",
    "organization_knowledge_acceptedknowledgerevision",
    "organization_knowledge_knowledgeobject",
    "organization_knowledge_knowledgerevision",
    "organization_knowledge_knowledgecandidate",
    "organization_knowledge_knowledgeevidence",
    "organization_knowledge_knowledgeaccesspolicy",
    "organization_knowledge_knowledgecandidateinput",
    "organization_knowledge_knowledgetombstone",
    "organization_knowledge_acceptedknowledgeinvalidation",
    "organization_knowledge_acceptedknowledgeretraction",
    "organization_knowledge_acceptedknowledgerelationship",
    "organization_knowledge_brainpage",
    "organization_knowledge_brainclaim",
    "organization_knowledge_brainpagerevision",
    "organization_knowledge_playbook",
    "organization_knowledge_playbook_slot",
    "organization_knowledge_playbook_source_binding",
    "organization_knowledge_motion_brief",
)

TIME_BEARING = (
    "organization_knowledge_acceptedknowledgerevision",
    "organization_knowledge_knowledgeobject",
)

BUMP_FUNCTION_SQL = f"""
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


def apply_guard(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        cursor.execute(BUMP_FUNCTION_SQL)
        cursor.execute(f"""
ALTER TABLE "{VERSION_TABLE}" ENABLE ROW LEVEL SECURITY;
ALTER TABLE "{VERSION_TABLE}" FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{VERSION_POLICY}" ON "{VERSION_TABLE}";
CREATE POLICY "{VERSION_POLICY}" ON "{VERSION_TABLE}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
""")
        for table in GUARD_TABLES:
            cursor.execute(f'DROP TRIGGER IF EXISTS "{TRIGGER_NAME}" ON "{table}"')
            cursor.execute(
                f'CREATE TRIGGER "{TRIGGER_NAME}"'
                f' AFTER INSERT OR UPDATE OR DELETE ON "{table}"'
                f" FOR EACH ROW EXECUTE FUNCTION {BUMP_FUNCTION}()"
            )
        backfill_library_versions(cursor)


def backfill_library_versions(cursor):
    """One version row per existing organization, each written under its own bind.

    The version table is FORCE-RLS, so the migration connection is subject to the
    policy. ``bind_organization_migration_session`` is the only admissible writer
    of ``app.org_id`` in a data migration; the bind is transaction-local, so the
    next organization simply overwrites it and the migration transaction's end
    releases the last one.
    """

    from tenancy.rls import bind_organization_migration_session

    using = cursor.db.alias
    cursor.execute("SELECT id FROM users_organization ORDER BY id")
    organization_ids = [row[0] for row in cursor.fetchall()]
    if not organization_ids:
        return
    for organization_id in organization_ids:
        bind_organization_migration_session(str(organization_id), using=using)
        cursor.execute(
            f"""
INSERT INTO "{VERSION_TABLE}" (organization_id, version, next_deadline, updated_at)
SELECT %s::uuid, 1,
       (
         SELECT min(deadline)
           FROM (
             SELECT min(valid_until) AS deadline
               FROM "{TIME_BEARING[0]}"
              WHERE organization_id = %s
                AND valid_until > statement_timestamp()
             UNION ALL
             SELECT min(retention_until)
               FROM "{TIME_BEARING[1]}"
              WHERE organization_id = %s
                AND retention_until > statement_timestamp()
           ) AS deadlines
       ),
       statement_timestamp()
ON CONFLICT (organization_id) DO NOTHING
""",
            [organization_id, organization_id, organization_id],
        )


def remove_guard(apps, schema_editor):
    """Drop only what this migration added: nineteen triggers and one function.

    The version table, its policy and the deadline index are removed by the
    reverse of the operations that created them.
    """

    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for table in GUARD_TABLES:
            cursor.execute(f'DROP TRIGGER IF EXISTS "{TRIGGER_NAME}" ON "{table}"')
        cursor.execute(f'DROP FUNCTION IF EXISTS {BUMP_FUNCTION}()')


class Migration(migrations.Migration):

    dependencies = [
        ("organization_knowledge", "0023_backfill_accepted_identity_key"),
    ]

    operations = [
        migrations.CreateModel(
            name="KnowledgeLibraryVersion",
            fields=[
                (
                    "organization",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="knowledge_library_version",
                        serialize=False,
                        to="users.organization",
                    ),
                ),
                ("version", models.BigIntegerField(default=0)),
                ("next_deadline", models.DateTimeField(blank=True, null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={"ordering": ["organization"]},
            managers=[("all_objects", django.db.models.manager.Manager())],
        ),
        migrations.AddIndex(
            model_name="acceptedknowledgerevision",
            index=models.Index(
                fields=["organization", "valid_until"],
                name="ok_revision_valid_until_idx",
            ),
        ),
        migrations.RunPython(apply_guard, remove_guard),
    ]
