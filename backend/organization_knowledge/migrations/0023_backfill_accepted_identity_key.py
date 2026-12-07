"""Backfill the catalog identity key of every accepted revision that has none.

Idempotent, batched and resumable. It cannot hold a long lock:

* ``atomic = False``, so no transaction spans the run; each batch of ``BATCH`` revisions
  is its own short transaction, committed before the next starts.
* a batch only reads the revision and projection tables (no lock that blocks a writer)
  and inserts into the new table, which nothing else reads until the catalog switches.
* ``NOT EXISTS`` selects only revisions without a key and ``ON CONFLICT DO NOTHING``
  makes a concurrent writer harmless, so a run that is stopped, repeated or overlapped
  with the live service finishes the same job. Re-running writes zero rows.
* every batch binds the organization (the table is FORCE ROW LEVEL SECURITY), so a batch
  never sees or writes another organization's rows.

The key SQL below is a FROZEN copy of ``identity_key.annotate_identity``: a migration
must replay against the schema of its own time, so it imports nothing from the app, and
``test_accepted_identity_key.py`` pins this text to the live builder on every payload
shape that matters. Measured on 120k revisions for one organization in a model-built
schema: see the slice report; the cost is one pass of the revision table in
``BATCH``-row steps.
"""

from django.db import migrations, transaction

BATCH = 5000
ORGANIZATION_PAGE = 200
KEY_TABLE = "organization_knowledge_acceptedknowledgeidentitykey"
REVISION_TABLE = "organization_knowledge_acceptedknowledgerevision"
PROJECTION_TABLE = "organization_knowledge_acceptedknowledgeprojection"
WHITESPACE = "".join(chr(value) for value in range(0x3100) if chr(value).isspace())

BACKFILL_SQL = f"""
WITH batch AS (
  SELECT r.id, r.organization_id, r.payload, p.object_type, p.subject_ref
  FROM {REVISION_TABLE} r
  JOIN {PROJECTION_TABLE} p ON p.id = r.projection_id AND p.organization_id = r.organization_id
  WHERE r.organization_id = %(organization)s
    AND NOT EXISTS (SELECT 1 FROM {KEY_TABLE} k WHERE k.revision_id = r.id)
  ORDER BY r.id
  LIMIT %(batch)s
), named AS (
  SELECT b.*,
    (jsonb_typeof(b.payload -> 'subject_type') = 'string'
     AND jsonb_typeof(b.payload -> 'subject_id') = 'string'
     AND NOT (btrim(b.payload ->> 'subject_type', %(whitespace)s) = '')
     AND NOT (btrim(b.payload ->> 'subject_id', %(whitespace)s) = '')) AS is_named
  FROM batch b
)
INSERT INTO {KEY_TABLE} (revision_id, organization_id, identity_key, created_at)
SELECT n.id, n.organization_id,
  'entity:'
  || COALESCE(CASE WHEN n.is_named THEN btrim(n.payload ->> 'subject_type', %(whitespace)s)
                   ELSE btrim(n.object_type, %(whitespace)s) END, '')
  || ':'
  || COALESCE(regexp_replace(
       CASE WHEN n.is_named THEN btrim(n.payload ->> 'subject_id', %(whitespace)s)
            ELSE btrim(n.subject_ref, %(whitespace)s) END,
       '^(entity:[^:]+:)+', ''), ''),
  now()
FROM named n
ON CONFLICT (revision_id) DO NOTHING
"""


def backfill_organization(connection, organization_id) -> int:
    """Write the missing keys of one organization, one short transaction per batch."""
    from tenancy.rls import bind_organization_migration_session

    total = 0
    while True:
        with transaction.atomic(using=connection.alias):
            if not bind_organization_migration_session(
                str(organization_id), using=connection.alias
            ):
                raise RuntimeError("identity key backfill could not bind the organization")
            with connection.cursor() as cursor:
                cursor.execute(
                    BACKFILL_SQL,
                    {
                        "organization": str(organization_id),
                        "batch": BATCH,
                        "whitespace": WHITESPACE,
                    },
                )
                written = cursor.rowcount
                # INSERT's row count reports wins, not selected rows or exhaustion.
                # A statement can wait on 5000 concurrent keys and win none while
                # revision5001 still needs a key. This new READ COMMITTED snapshot
                # sees those commits and tests the actual missing set.
                cursor.execute(
                    f"SELECT EXISTS (SELECT 1 FROM {REVISION_TABLE} r "
                    f"WHERE r.organization_id = %s AND NOT EXISTS "
                    f"(SELECT 1 FROM {KEY_TABLE} k WHERE k.revision_id = r.id))",
                    [str(organization_id)],
                )
                remaining = cursor.fetchone()[0]
        total += written
        if not remaining:
            return total


def backfill(apps, schema_editor):
    connection = schema_editor.connection
    if connection.vendor != "postgresql":
        return
    organization_model = apps.get_model("users", "Organization")
    last = None
    while True:
        window = organization_model._default_manager.using(connection.alias).order_by("id")
        if last is not None:
            window = window.filter(id__gt=last)
        ids = list(window.values_list("id", flat=True)[:ORGANIZATION_PAGE])
        if not ids:
            return
        for organization_id in ids:
            backfill_organization(connection, organization_id)
        last = ids[-1]


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("organization_knowledge", "0022_accepted_identity_key"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
