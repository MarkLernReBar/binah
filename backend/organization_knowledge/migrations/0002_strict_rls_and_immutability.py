"""Enforce Organization Knowledge isolation and append-only history in Postgres.

The ORM is deliberately defensive, but it is not the authorization boundary.
This migration makes the database fail closed when no organization scope is
set, forces RLS even for the table owner, and prevents history rows or linked
records from being rewritten behind the service API.
"""

from __future__ import annotations

from django.db import migrations


TABLES = (
    "organization_knowledge_knowledgeobject",
    "organization_knowledge_knowledgerevision",
    "organization_knowledge_knowledgeevidence",
    "organization_knowledge_knowledgetombstone",
    "organization_knowledge_knowledgeinvalidation",
    "organization_knowledge_knowledgerelationship",
    "organization_knowledge_knowledgeaccessreceipt",
)

IMMUTABLE_TABLES = (
    "organization_knowledge_knowledgerevision",
    "organization_knowledge_knowledgeevidence",
    "organization_knowledge_knowledgetombstone",
    "organization_knowledge_knowledgeinvalidation",
    "organization_knowledge_knowledgerelationship",
    "organization_knowledge_knowledgeaccessreceipt",
)


def _enable_rls_sql(table_name: str) -> str:
    policy_name = f"{table_name}_strict_tenant_isolation"
    return f"""
ALTER TABLE \"{table_name}\" ENABLE ROW LEVEL SECURITY;
ALTER TABLE \"{table_name}\" FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS \"{policy_name}\" ON \"{table_name}\";
CREATE POLICY \"{policy_name}\" ON \"{table_name}\"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
"""


def _disable_rls_sql(table_name: str) -> str:
    policy_name = f"{table_name}_strict_tenant_isolation"
    return f"""
DROP POLICY IF EXISTS \"{policy_name}\" ON \"{table_name}\";
ALTER TABLE \"{table_name}\" NO FORCE ROW LEVEL SECURITY;
ALTER TABLE \"{table_name}\" DISABLE ROW LEVEL SECURITY;
"""


def _create_trigger_sql(table_name: str) -> str:
    trigger_name = f"{table_name}_immutable_history"
    return f"""
DROP TRIGGER IF EXISTS \"{trigger_name}\" ON \"{table_name}\";
CREATE TRIGGER \"{trigger_name}\"
  BEFORE UPDATE OR DELETE ON \"{table_name}\"
  FOR EACH ROW EXECUTE FUNCTION organization_knowledge_reject_history_mutation();
"""


def _drop_trigger_sql(table_name: str) -> str:
    return (
        f'DROP TRIGGER IF EXISTS "{table_name}_immutable_history" '
        f'ON "{table_name}";'
    )


IMMUTABILITY_FUNCTION = """
CREATE OR REPLACE FUNCTION organization_knowledge_reject_history_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  RAISE EXCEPTION 'Organization Knowledge history is append-only: %% on %%',
    TG_OP, TG_TABLE_NAME USING ERRCODE = '55006';
END;
$$;
"""


OBJECT_GUARD_FUNCTION = """
CREATE OR REPLACE FUNCTION organization_knowledge_guard_object_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'Knowledge objects are tombstoned, not hard-deleted'
      USING ERRCODE = '55006';
  END IF;
  IF NEW.organization_id <> OLD.organization_id
     OR NEW.provider_key <> OLD.provider_key
     OR NEW.object_type <> OLD.object_type
     OR NEW.source_ref <> OLD.source_ref THEN
    RAISE EXCEPTION 'Knowledge object identity is immutable'
      USING ERRCODE = '55006';
  END IF;
  IF OLD.status = 'tombstoned' AND NEW.status <> 'tombstoned' THEN
    RAISE EXCEPTION 'Tombstoned knowledge objects cannot be reactivated'
      USING ERRCODE = '55006';
  END IF;
  IF OLD.deleted_at IS NOT NULL AND NEW.deleted_at IS NULL THEN
    RAISE EXCEPTION 'Tombstoned knowledge objects cannot be resurrected'
      USING ERRCODE = '55006';
  END IF;
  RETURN NEW;
END;
$$;
"""


LINK_VALIDATION_FUNCTION = """
CREATE OR REPLACE FUNCTION organization_knowledge_validate_links()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  linked_org uuid;
  linked_object uuid;
  linked_tombstone_org uuid;
  linked_revision_org uuid;
  linked_revision_object uuid;
BEGIN
  IF TG_TABLE_NAME = 'organization_knowledge_knowledgeobject' THEN
    IF NEW.current_revision_id IS NOT NULL THEN
      SELECT organization_id, knowledge_object_id
        INTO linked_org, linked_object
        FROM organization_knowledge_knowledgerevision
       WHERE id = NEW.current_revision_id;
      IF linked_org IS NULL OR linked_org <> NEW.organization_id
         OR linked_object <> NEW.id THEN
        RAISE EXCEPTION 'Current knowledge revision must belong to the same object and organization'
          USING ERRCODE = '23514';
      END IF;
    END IF;
    RETURN NEW;
  END IF;

  IF TG_TABLE_NAME = 'organization_knowledge_knowledgerevision' THEN
    SELECT organization_id INTO linked_org
      FROM organization_knowledge_knowledgeobject
     WHERE id = NEW.knowledge_object_id;
    IF linked_org IS NULL OR linked_org <> NEW.organization_id THEN
      RAISE EXCEPTION 'Knowledge revision and object organizations must match'
        USING ERRCODE = '23514';
    END IF;
    IF NEW.supersedes_revision_id IS NOT NULL THEN
      SELECT organization_id, knowledge_object_id INTO linked_revision_org, linked_revision_object
        FROM organization_knowledge_knowledgerevision
       WHERE id = NEW.supersedes_revision_id;
      IF linked_revision_org IS NULL OR linked_revision_org <> NEW.organization_id
         OR linked_revision_object <> NEW.knowledge_object_id THEN
        RAISE EXCEPTION 'Superseded revision must belong to the same object and organization'
          USING ERRCODE = '23514';
      END IF;
    END IF;
    RETURN NEW;
  END IF;

  IF TG_TABLE_NAME = 'organization_knowledge_knowledgeevidence' THEN
    SELECT organization_id INTO linked_org
      FROM organization_knowledge_knowledgerevision
     WHERE id = NEW.revision_id;
    IF linked_org IS NULL OR linked_org <> NEW.organization_id THEN
      RAISE EXCEPTION 'Knowledge evidence and revision organizations must match'
        USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;

  IF TG_TABLE_NAME = 'organization_knowledge_knowledgeinvalidation' THEN
    SELECT organization_id INTO linked_tombstone_org
      FROM organization_knowledge_knowledgetombstone
     WHERE id = NEW.tombstone_id;
    SELECT organization_id INTO linked_revision_org
      FROM organization_knowledge_knowledgerevision
     WHERE id = NEW.revision_id;
    IF linked_tombstone_org IS NULL OR linked_tombstone_org <> NEW.organization_id
       OR linked_revision_org IS NULL OR linked_revision_org <> NEW.organization_id THEN
      RAISE EXCEPTION 'Invalidation links must stay inside one organization'
        USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;

  IF TG_TABLE_NAME = 'organization_knowledge_knowledgerelationship' THEN
    SELECT organization_id INTO linked_org
      FROM organization_knowledge_knowledgeobject
     WHERE id = NEW.source_object_id;
    IF linked_org IS NULL OR linked_org <> NEW.organization_id THEN
      RAISE EXCEPTION 'Relationship source must belong to the same organization'
        USING ERRCODE = '23514';
    END IF;
    SELECT organization_id INTO linked_org
      FROM organization_knowledge_knowledgeobject
     WHERE id = NEW.target_object_id;
    IF linked_org IS NULL OR linked_org <> NEW.organization_id THEN
      RAISE EXCEPTION 'Relationship target must belong to the same organization'
        USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;

  IF TG_TABLE_NAME = 'organization_knowledge_knowledgeaccessreceipt' THEN
    IF NEW.target_revision_id IS NOT NULL THEN
      SELECT organization_id INTO linked_revision_org
        FROM organization_knowledge_knowledgerevision
       WHERE id = NEW.target_revision_id;
      IF linked_revision_org IS NULL OR linked_revision_org <> NEW.organization_id THEN
        RAISE EXCEPTION 'Receipt revision target must belong to the same organization'
          USING ERRCODE = '23514';
      END IF;
    END IF;
    IF NEW.target_tombstone_id IS NOT NULL THEN
      SELECT organization_id INTO linked_tombstone_org
        FROM organization_knowledge_knowledgetombstone
       WHERE id = NEW.target_tombstone_id;
      IF linked_tombstone_org IS NULL OR linked_tombstone_org <> NEW.organization_id THEN
        RAISE EXCEPTION 'Receipt tombstone target must belong to the same organization'
          USING ERRCODE = '23514';
      END IF;
    END IF;
    RETURN NEW;
  END IF;

  RETURN NEW;
END;
$$;
"""


OBJECT_TRIGGER_SQL = """
DROP TRIGGER IF EXISTS organization_knowledge_object_guard ON organization_knowledge_knowledgeobject;
CREATE TRIGGER organization_knowledge_object_guard
  BEFORE INSERT OR UPDATE OR DELETE ON organization_knowledge_knowledgeobject
  FOR EACH ROW EXECUTE FUNCTION organization_knowledge_guard_object_update();
DROP TRIGGER IF EXISTS organization_knowledge_object_link_validation ON organization_knowledge_knowledgeobject;
CREATE TRIGGER organization_knowledge_object_link_validation
  BEFORE INSERT OR UPDATE ON organization_knowledge_knowledgeobject
  FOR EACH ROW EXECUTE FUNCTION organization_knowledge_validate_links();
"""


def _apply(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    sql = "\n".join(_enable_rls_sql(table) for table in TABLES)
    sql += f"\n{IMMUTABILITY_FUNCTION}\n{OBJECT_GUARD_FUNCTION}\n{LINK_VALIDATION_FUNCTION}\n"
    sql += "\n".join(_create_trigger_sql(table) for table in IMMUTABLE_TABLES)
    sql += f"\n{OBJECT_TRIGGER_SQL}\n"
    link_tables = (
        "organization_knowledge_knowledgerevision",
        "organization_knowledge_knowledgeevidence",
        "organization_knowledge_knowledgeinvalidation",
        "organization_knowledge_knowledgerelationship",
        "organization_knowledge_knowledgeaccessreceipt",
    )
    for table in link_tables:
        trigger_name = f"{table}_link_validation"
        sql += f"""
DROP TRIGGER IF EXISTS \"{trigger_name}\" ON \"{table}\";
CREATE TRIGGER \"{trigger_name}\"
  BEFORE INSERT ON \"{table}\"
  FOR EACH ROW EXECUTE FUNCTION organization_knowledge_validate_links();
"""
    schema_editor.execute(sql)


def _reverse(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    sql = _drop_trigger_sql("organization_knowledge_knowledgeobject")
    for table in (
        "organization_knowledge_knowledgerevision",
        "organization_knowledge_knowledgeevidence",
        "organization_knowledge_knowledgeinvalidation",
        "organization_knowledge_knowledgerelationship",
        "organization_knowledge_knowledgeaccessreceipt",
    ):
        sql += f'\nDROP TRIGGER IF EXISTS "{table}_link_validation" ON "{table}";'
    for table in reversed(IMMUTABLE_TABLES):
        sql += f"\n{_drop_trigger_sql(table)}"
    sql += """
DROP TRIGGER IF EXISTS organization_knowledge_object_link_validation ON organization_knowledge_knowledgeobject;
DROP FUNCTION IF EXISTS organization_knowledge_validate_links();
DROP FUNCTION IF EXISTS organization_knowledge_guard_object_update();
DROP FUNCTION IF EXISTS organization_knowledge_reject_history_mutation();
"""
    sql += "\n".join(_disable_rls_sql(table) for table in reversed(TABLES))
    schema_editor.execute(sql)


class Migration(migrations.Migration):
    dependencies = [
        ("organization_knowledge", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(_apply, _reverse),
    ]
