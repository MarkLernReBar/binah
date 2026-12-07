"""Make the assistant receipt append-only and tenant-isolated in Postgres.

The Python model refuses an update, and that guard is not the authorization
boundary: application code can be wrong, a management shell can bypass it, and a
future caller can assemble a queryset instead of a save. This migration is the
database's own answer, and it copies the two mechanisms Organization Knowledge
already uses on its receipt table:

* ``ENABLE`` + ``FORCE ROW LEVEL SECURITY`` with the strict predicate
  ``organization_id::text = current_setting('app.org_id', true)``. Strict, not
  advisory: the table exists only to be read and written inside a bound request,
  and every path in this app binds before it touches the table.
* a ``BEFORE UPDATE OR DELETE`` trigger that raises. A receipt is evidence; the
  database refuses to rewrite evidence.

The function is this app's own, not a reuse of the knowledge one: two apps sharing
one mutation guard is one app's migration away from breaking the other.
"""

from __future__ import annotations

from django.db import migrations

TABLE = "knowledge_assistant_assistantknowledgereceipt"
#: Postgres truncates identifiers at 63 characters, and a truncated policy name that
#: only the database knows is a name no migration or test can drop reliably. Kept short.
POLICY = "knowledge_assistant_receipt_tenant_isolation"
FUNCTION = "knowledge_assistant_reject_receipt_mutation"
TRIGGER = f"{TABLE}_append_only"

FORWARD = f"""
CREATE OR REPLACE FUNCTION {FUNCTION}()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  RAISE EXCEPTION 'Assistant Knowledge receipts are append-only: % on %',
    TG_OP, TG_TABLE_NAME USING ERRCODE = '55006';
END;
$$;

ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY;
ALTER TABLE "{TABLE}" FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{POLICY}" ON "{TABLE}";
CREATE POLICY "{POLICY}" ON "{TABLE}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));

DROP TRIGGER IF EXISTS "{TRIGGER}" ON "{TABLE}";
CREATE TRIGGER "{TRIGGER}"
  BEFORE UPDATE OR DELETE ON "{TABLE}"
  FOR EACH ROW EXECUTE FUNCTION {FUNCTION}();
"""

REVERSE = f"""
DROP TRIGGER IF EXISTS "{TRIGGER}" ON "{TABLE}";
ALTER TABLE "{TABLE}" NO FORCE ROW LEVEL SECURITY;
ALTER TABLE "{TABLE}" DISABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{POLICY}" ON "{TABLE}";
DROP FUNCTION IF EXISTS {FUNCTION}();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("knowledge_assistant", "0001_initial"),
    ]

    operations = [
        migrations.RunSQL(FORWARD, REVERSE),
    ]
