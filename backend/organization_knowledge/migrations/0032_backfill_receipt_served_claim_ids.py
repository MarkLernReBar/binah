"""Backfill the derived served-claim column of every receipt that has none.

Idempotent, batched, resumable, and it holds no lock that blocks a writer:

* ``atomic = False``: no transaction spans the run. Each batch of ``BATCH``
  receipts is its own short transaction, committed before the next starts.
* every batch binds the organization first -- the table is FORCE ROW LEVEL
  SECURITY, and an unbound batch would silently update zero rows
  (``bind_organization_migration_session``, the same rule ``0023`` follows).
* it selects only rows whose ``served_claim_ids`` IS NULL, so a run that is
  stopped, repeated or overlapped with the live service finishes the same job and
  a re-run writes zero rows.
* the guard narrowed by 0031 permits exactly this update: the statement sets
  ``served_claim_ids`` and nothing else.

THE SQL BELOW IS A FROZEN COPY of ``models.served_claim_ids_for``: a migration
must replay against the schema of its own time, so it imports nothing from the
app, and ``tests/test_access_grants.py`` pins this text to the live function on
every payload shape that matters. It reads ``resolve`` from ``claims`` and every
other operation from ``selection.included``, keeps first-seen order, de-duplicates,
ignores non-object items and blank ids, and drops ids longer than 64 characters
(no revision id can be that long; an unbounded value would grow an append-only
audit row without limit). One difference is deliberate and recorded: Python's
``str.strip()`` also strips non-ASCII whitespace, the SQL ``btrim`` strips the
ASCII set, and an id carrying non-ASCII whitespace cannot be a revision id, so the
read's answer is the same either way.

Measured on a local staging-shaped corpus (5,674 accepted pages, 131,002 receipts,
1,195 of them from today): see the PR body for the run time of this migration.
"""

from django.db import migrations, transaction

BATCH = 2000
RECEIPT_TABLE = "organization_knowledge_knowledgeaccessreceipt"
WHITESPACE = " \t\n\r\f\v"

BACKFILL_SQL = f"""
WITH batch AS (
  SELECT id, operation, result_payload
  FROM {RECEIPT_TABLE}
  WHERE organization_id = %(organization)s
    AND served_claim_ids IS NULL
  ORDER BY created_at, id
  LIMIT %(batch)s
), items AS (
  SELECT b.id AS receipt_id,
         CASE
           WHEN b.operation = 'resolve' THEN b.result_payload -> 'claims'
           ELSE b.result_payload -> 'selection' -> 'included'
         END AS included
  FROM batch b
), elements AS (
  SELECT i.receipt_id, e.value AS item, e.ordinality
  FROM items i
  CROSS JOIN LATERAL jsonb_array_elements(
    CASE WHEN jsonb_typeof(i.included) = 'array' THEN i.included ELSE '[]'::jsonb END
  ) WITH ORDINALITY AS e(value, ordinality)
), claims AS (
  SELECT receipt_id, btrim(item ->> 'claim_id', %(whitespace)s) AS claim_id, ordinality
  FROM elements
  WHERE jsonb_typeof(item) = 'object'
), kept AS (
  SELECT receipt_id, claim_id, MIN(ordinality) AS first_ord
  FROM claims
  WHERE claim_id IS NOT NULL AND claim_id <> '' AND length(claim_id) <= 64
  GROUP BY receipt_id, claim_id
), derived AS (
  SELECT receipt_id, array_agg(claim_id ORDER BY first_ord) AS claim_ids
  FROM kept
  GROUP BY receipt_id
)
UPDATE {RECEIPT_TABLE} AS r
SET served_claim_ids = COALESCE(d.claim_ids, ARRAY[]::text[])
FROM (
  SELECT b.id AS receipt_id, d.claim_ids
  FROM batch b
  LEFT JOIN derived d ON d.receipt_id = b.id
) AS d
WHERE r.id = d.receipt_id
"""


def backfill_organization(connection, organization_id) -> int:
    """Write the missing derived ids of one organization, one short batch at a time."""

    from tenancy.rls import bind_organization_migration_session

    total = 0
    while True:
        with transaction.atomic(using=connection.alias):
            if not bind_organization_migration_session(
                str(organization_id), using=connection.alias
            ):
                raise RuntimeError(
                    "served claim id backfill could not bind the organization"
                )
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
        total += written
        if written < BATCH:
            return total


ORGANIZATION_PAGE = 200


def backfill(apps, schema_editor):
    connection = schema_editor.connection
    if connection.vendor != "postgresql":
        # The column exists in the shared model state; only PostgreSQL carries the
        # guard and this backfill (see 0031). A sqlite replay must not fail here.
        return
    # Enumerating the receipts directly would be an UNBOUND read on a FORCE ROW
    # LEVEL SECURITY table: it returns zero rows under the deployed migrator, the
    # loop would do nothing, the migration would report success and the read would
    # keep parsing every receipt. Read the tenants from the organization table
    # (the same page walk 0023 uses) and bind each one before touching its rows.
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
        ("organization_knowledge", "0031_knowledgeaccessreceipt_served_claim_ids"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
