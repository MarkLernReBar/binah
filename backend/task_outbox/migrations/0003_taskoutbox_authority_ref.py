from __future__ import annotations

from django.db import migrations, models

TABLE_NAME = "task_outbox_taskoutbox"

FORWARD_IMMUTABILITY_SQL = f"""
CREATE OR REPLACE FUNCTION task_outbox_reject_admitted_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.organization_id IS DISTINCT FROM OLD.organization_id
       OR NEW.task_name IS DISTINCT FROM OLD.task_name
       OR NEW.lane IS DISTINCT FROM OLD.lane
       OR NEW.payload IS DISTINCT FROM OLD.payload
       OR NEW.principal IS DISTINCT FROM OLD.principal
       OR NEW.authority_ref IS DISTINCT FROM OLD.authority_ref
       OR NEW.request_hash IS DISTINCT FROM OLD.request_hash
       OR NEW.outbox_priority IS DISTINCT FROM OLD.outbox_priority
       OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
    THEN
        RAISE EXCEPTION 'TaskOutbox admitted fields are immutable'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
"""

REVERSE_IMMUTABILITY_SQL = f"""
CREATE OR REPLACE FUNCTION task_outbox_reject_admitted_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.organization_id IS DISTINCT FROM OLD.organization_id
       OR NEW.task_name IS DISTINCT FROM OLD.task_name
       OR NEW.lane IS DISTINCT FROM OLD.lane
       OR NEW.payload IS DISTINCT FROM OLD.payload
       OR NEW.principal IS DISTINCT FROM OLD.principal
       OR NEW.request_hash IS DISTINCT FROM OLD.request_hash
       OR NEW.outbox_priority IS DISTINCT FROM OLD.outbox_priority
       OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
    THEN
        RAISE EXCEPTION 'TaskOutbox admitted fields are immutable'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
"""


def _replace_postgres_guard(apps, schema_editor) -> None:
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(FORWARD_IMMUTABILITY_SQL)


def _restore_postgres_guard(apps, schema_editor) -> None:
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(REVERSE_IMMUTABILITY_SQL)


class Migration(migrations.Migration):
    dependencies = [("task_outbox", "0002_task_outbox_constraints")]

    operations = [
        migrations.AddField(
            model_name="taskoutbox",
            name="authority_ref",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.RunPython(_replace_postgres_guard, _restore_postgres_guard),
    ]
