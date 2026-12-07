"""Narrow the receipt history guard to allow the derived usage column.

WHY.  ``GET /api/v1/organization-knowledge/workspace/`` reports how often each
claim was served, and the only record of that is
``KnowledgeAccessReceipt.result_payload`` as JSON. The read parsed every receipt of
the organization to answer it: 131,731 rows on staging, 7,663 ms for that one
statement inside a 35,349 ms request that never answered within 60 s over HTTP,
and it grows with every knowledge read the product records. The claim ids become a
column so the read can filter by claim instead of by receipt.

WHY THIS MIGRATION LOOKS THE WAY IT DOES.  The receipt table is append-only:
``0002_strict_rls_and_immutability`` installs
``organization_knowledge_reject_history_mutation`` as ``BEFORE UPDATE OR DELETE``
and it raises ``55006`` for every row with no escape hatch, so a backfill (0032)
was impossible. The guard is **not** removed and its shared function is **not**
touched -- other tables still use it. This migration replaces the trigger on THIS
table only with ``ok_receipt_reject_history_mutation``, which refuses every
``DELETE`` and every ``UPDATE`` whose row differs in any column other than
``served_claim_ids``. The payload and each audit field stay exactly as append-only
as they were, the column is derived from the payload at insert (see
``models.served_claim_ids_for``), and ``tests/test_access_grants.py`` proves both
directions: a payload-changing UPDATE still raises, and only the derived column
can be set.

The column is nullable on purpose and carries NO default, in DDL or in the model:
NULL means "not derived yet" -- every row that exists before 0032, and any row a
future writer inserts without going through ``save`` -- so the read can tell that
state apart from a receipt that genuinely served no claim (``[]``), the NULL-window
parse counts it, and 0032 can select exactly the rows that still need it. A default
of ``[]`` would let a bypassed writer look derived-and-empty (silently
under-counting) instead of falling into that window.

ROLLBACK is ``DROP COLUMN`` plus restoring the original trigger, i.e. exactly the
prior schema and the prior guard. Nothing else changes: no rewrite, no lock
window, no new table.
"""

from django.contrib.postgres.fields import ArrayField
from django.db import migrations, models

GUARD_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION ok_receipt_reject_history_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'Organization Knowledge history is append-only: % on %',
      TG_OP, TG_TABLE_NAME USING ERRCODE = '55006';
  END IF;
  IF (to_jsonb(NEW) - 'served_claim_ids') <> (to_jsonb(OLD) - 'served_claim_ids') THEN
    RAISE EXCEPTION 'Organization Knowledge history is append-only: % on %',
      TG_OP, TG_TABLE_NAME USING ERRCODE = '55006';
  END IF;
  RETURN NEW;
END;
$$;
"""

DROP_GUARD_FUNCTION_SQL = "DROP FUNCTION IF EXISTS ok_receipt_reject_history_mutation()"

TABLE = "organization_knowledge_knowledgeaccessreceipt"
TRIGGER = "organization_knowledge_knowledgeaccessreceipt_immutable_history"

CREATE_TRIGGER_SQL = f"""
DROP TRIGGER IF EXISTS "{TRIGGER}" ON "{TABLE}";
CREATE TRIGGER "{TRIGGER}"
  BEFORE UPDATE OR DELETE ON "{TABLE}"
  FOR EACH ROW EXECUTE FUNCTION ok_receipt_reject_history_mutation();
"""

RESTORE_TRIGGER_SQL = f"""
DROP TRIGGER IF EXISTS "{TRIGGER}" ON "{TABLE}";
CREATE TRIGGER "{TRIGGER}"
  BEFORE UPDATE OR DELETE ON "{TABLE}"
  FOR EACH ROW EXECUTE FUNCTION organization_knowledge_reject_history_mutation();
"""


def install_guard(apps, schema_editor):
    """PostgreSQL only: the shared model state carries the column everywhere."""

    connection = schema_editor.connection
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(GUARD_FUNCTION_SQL)
        cursor.execute(CREATE_TRIGGER_SQL)


def remove_guard(apps, schema_editor):
    connection = schema_editor.connection
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(RESTORE_TRIGGER_SQL)
        cursor.execute(DROP_GUARD_FUNCTION_SQL)


class Migration(migrations.Migration):

    dependencies = [
        ("organization_knowledge", "0030_library_search_text_indexes"),
    ]

    operations = [
        migrations.RunPython(install_guard, remove_guard),
        # A plain ADD COLUMN with NO default: a default would write ``[]`` into every
        # existing row and 0031 would have nothing to distinguish "not derived yet"
        # from "served no claim". The model's Python default is state, not DDL.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name="knowledgeaccessreceipt",
                    name="served_claim_ids",
                    field=ArrayField(models.TextField(), null=True, blank=True, default=None),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    sql=f'ALTER TABLE "{TABLE}" ADD COLUMN "served_claim_ids" text[] NULL',
                    reverse_sql=f'ALTER TABLE "{TABLE}" DROP COLUMN "served_claim_ids"',
                ),
            ],
        ),
    ]
