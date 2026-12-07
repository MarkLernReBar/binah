from __future__ import annotations

import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

DEAD_LETTER_TABLE = "task_outbox_taskoutboxdeadletter"
DEAD_LETTER_POLICY = f"{DEAD_LETTER_TABLE}_tenant_isolation"

DEAD_LETTER_RLS_SQL = f"""
ALTER TABLE "{DEAD_LETTER_TABLE}" ENABLE ROW LEVEL SECURITY;
ALTER TABLE "{DEAD_LETTER_TABLE}" FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{DEAD_LETTER_POLICY}" ON "{DEAD_LETTER_TABLE}";
CREATE POLICY "{DEAD_LETTER_POLICY}" ON "{DEAD_LETTER_TABLE}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
"""

DEAD_LETTER_GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION task_outbox_reject_deadletter_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF jsonb_typeof(NEW.safe_snapshot) IS DISTINCT FROM 'object'
           OR NOT (NEW.safe_snapshot ?& ARRAY[
                'outbox_ref', 'final_attempt_count', 'final_status'
           ])
           OR EXISTS (
                SELECT 1
                  FROM jsonb_object_keys(NEW.safe_snapshot) AS snapshot_keys(snapshot_key)
                 WHERE snapshot_key NOT IN ('outbox_ref', 'final_attempt_count', 'final_status')
           ) THEN
            RAISE EXCEPTION 'TaskOutboxDeadLetter safe snapshot contains non-safe data'
                USING ERRCODE = '23514';
        END IF;
        IF jsonb_typeof(NEW.safe_snapshot->'outbox_ref') IS DISTINCT FROM 'string'
           OR NEW.safe_snapshot->>'outbox_ref' <> NEW.source_outbox_id::text
           OR jsonb_typeof(NEW.safe_snapshot->'final_attempt_count') IS DISTINCT FROM 'number'
           OR NEW.safe_snapshot->>'final_attempt_count' <> '6'
           OR jsonb_typeof(NEW.safe_snapshot->'final_status') IS DISTINCT FROM 'string'
           OR NEW.safe_snapshot->>'final_status' <> 'poisoned'
        THEN
            RAISE EXCEPTION 'TaskOutboxDeadLetter safe snapshot values are invalid'
                USING ERRCODE = '23514';
        END IF;
        IF jsonb_typeof(NEW.error_history) IS DISTINCT FROM 'array'
           OR EXISTS (
                SELECT 1
                  FROM jsonb_array_elements(NEW.error_history) AS history_entries(history_entry)
                 WHERE jsonb_typeof(history_entry) IS DISTINCT FROM 'object'
                    OR EXISTS (
                        SELECT 1
                          FROM jsonb_object_keys(history_entry) AS history_keys(history_key)
                         WHERE history_key NOT IN ('code', 'attempt', 'at')
                    )
                    OR NOT (history_entry ? 'code')
                    OR NOT (history_entry ? 'attempt')
                    OR jsonb_typeof(history_entry->'code') IS DISTINCT FROM 'string'
                    OR (history_entry->>'code') !~ '^[a-z0-9][a-z0-9_.:-]{{0,119}}$'
                    OR jsonb_typeof(history_entry->'attempt') IS DISTINCT FROM 'number'
                    OR (history_entry->>'attempt') !~ '^[0-6]$'
                    OR (
                        history_entry ? 'at'
                        AND (
                            jsonb_typeof(history_entry->'at') IS DISTINCT FROM 'string'
                            OR (history_entry->>'at') !~
                               '^\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}(\\.\\d{{1,6}})?(Z|[+-]\\d{{2}}:\\d{{2}})$'
                        )
                    )
           ) THEN
            RAISE EXCEPTION 'TaskOutboxDeadLetter error history contains non-safe data'
                USING ERRCODE = '23514';
        END IF;
        IF NOT EXISTS (
            SELECT 1
              FROM task_outbox_taskoutbox AS source
             WHERE source.id = NEW.source_outbox_id
               AND source.organization_id = NEW.organization_id
        ) THEN
            RAISE EXCEPTION 'TaskOutboxDeadLetter organization must match its source outbox'
                USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'TaskOutboxDeadLetter records are immutable'
        USING ERRCODE = '23514';
END;
$$;

DROP TRIGGER IF EXISTS task_outbox_deadletter_immutable ON "{DEAD_LETTER_TABLE}";
CREATE TRIGGER task_outbox_deadletter_immutable
BEFORE INSERT OR UPDATE OR DELETE ON "{DEAD_LETTER_TABLE}"
FOR EACH ROW
EXECUTE FUNCTION task_outbox_reject_deadletter_update();
"""

DEAD_LETTER_REVERSE_SQL = f"""
DROP TRIGGER IF EXISTS task_outbox_deadletter_immutable ON "{DEAD_LETTER_TABLE}";
DROP FUNCTION IF EXISTS task_outbox_reject_deadletter_update();
DROP POLICY IF EXISTS "{DEAD_LETTER_POLICY}" ON "{DEAD_LETTER_TABLE}";
ALTER TABLE "{DEAD_LETTER_TABLE}" NO FORCE ROW LEVEL SECURITY;
ALTER TABLE "{DEAD_LETTER_TABLE}" DISABLE ROW LEVEL SECURITY;
"""


def _install_postgres_guards(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(DEAD_LETTER_RLS_SQL)
    schema_editor.execute(DEAD_LETTER_GUARD_SQL)


def _remove_postgres_guards(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(DEAD_LETTER_REVERSE_SQL)


class Migration(migrations.Migration):
    dependencies = [("task_outbox", "0001_task_outbox")]

    operations = [
        migrations.AddConstraint(
            model_name="taskoutbox",
            constraint=models.CheckConstraint(
                check=models.Q(("attempt_count__lte", 6)),
                name="taskout_attempt_max_six",
            ),
        ),
        migrations.CreateModel(
            name="TaskOutboxDeadLetter",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("safe_snapshot", models.JSONField()),
                ("error_history", models.JSONField(default=list)),
                (
                    "poisoned_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="task_outbox_dead_letters",
                        to="users.organization",
                    ),
                ),
                (
                    "source_outbox",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="dead_letter",
                        to="task_outbox.taskoutbox",
                    ),
                ),
            ],
            options={
                "ordering": ["created_at", "id"],
                "indexes": [
                    models.Index(
                        fields=["organization", "poisoned_at", "id"],
                        name="taskout_dlq_tenant_time_idx",
                    )
                ],
            },
            managers=[("all_objects", models.Manager())],
        ),
        migrations.RunPython(_install_postgres_guards, _remove_postgres_guards),
    ]
