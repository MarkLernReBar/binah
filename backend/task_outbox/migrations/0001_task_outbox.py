from __future__ import annotations

import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

TABLE_NAME = "task_outbox_taskoutbox"
POLICY_NAME = f"{TABLE_NAME}_tenant_isolation"


def _build_enable_rls_sql() -> str:
    policy_scope = "organization_id::text = current_setting('app.org_id', true)"
    return (
        f'ALTER TABLE "{TABLE_NAME}" ENABLE ROW LEVEL SECURITY;\n'
        f'ALTER TABLE "{TABLE_NAME}" FORCE ROW LEVEL SECURITY;\n'
        f'DROP POLICY IF EXISTS "{POLICY_NAME}" ON "{TABLE_NAME}";\n'
        f'CREATE POLICY "{POLICY_NAME}" ON "{TABLE_NAME}"\n'
        f"  USING ({policy_scope})\n"
        f"  WITH CHECK ({policy_scope});"
    )


def _build_disable_rls_sql() -> str:
    return (
        f'DROP POLICY IF EXISTS "{POLICY_NAME}" ON "{TABLE_NAME}";\n'
        f'ALTER TABLE "{TABLE_NAME}" NO FORCE ROW LEVEL SECURITY;\n'
        f'ALTER TABLE "{TABLE_NAME}" DISABLE ROW LEVEL SECURITY;'
    )


IMMUTABILITY_SQL = f"""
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

DROP TRIGGER IF EXISTS task_outbox_admitted_immutable ON "{TABLE_NAME}";
CREATE TRIGGER task_outbox_admitted_immutable
BEFORE UPDATE ON "{TABLE_NAME}"
FOR EACH ROW
EXECUTE FUNCTION task_outbox_reject_admitted_update();
"""

REVERSE_GUARD_SQL = f"""
DROP TRIGGER IF EXISTS task_outbox_admitted_immutable ON "{TABLE_NAME}";
DROP FUNCTION IF EXISTS task_outbox_reject_admitted_update();
"""


def _install_postgres_guards(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(_build_enable_rls_sql())
    schema_editor.execute(IMMUTABILITY_SQL)


def _remove_postgres_guards(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(REVERSE_GUARD_SQL)
    schema_editor.execute(_build_disable_rls_sql())


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("tenancy", "0001_enable_organization_rls"),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="TaskOutbox",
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
                ("task_name", models.CharField(max_length=255)),
                (
                    "lane",
                    models.CharField(
                        choices=[
                            ("interactive", "Interactive"),
                            ("default-batch", "Default batch"),
                            ("heavy-render", "Heavy render"),
                            ("crm-io", "CRM I/O"),
                            ("email-io", "Email I/O"),
                            ("beat-fanout", "Beat fan-out"),
                        ],
                        max_length=32,
                    ),
                ),
                ("payload", models.JSONField(default=dict)),
                ("principal", models.JSONField()),
                ("request_hash", models.CharField(max_length=64)),
                ("idempotency_key", models.CharField(blank=True, max_length=255)),
                ("outbox_priority", models.IntegerField(default=0)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("released", "Released"),
                            ("running", "Running"),
                            ("retry_pending", "Retry pending"),
                            ("done", "Done"),
                            ("poisoned", "Poisoned"),
                            ("cancelled", "Cancelled"),
                            ("archived", "Archived"),
                        ],
                        default="pending",
                        max_length=24,
                    ),
                ),
                ("available_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("released_at", models.DateTimeField(blank=True, null=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("lease_expires_at", models.DateTimeField(blank=True, null=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("attempt_count", models.PositiveIntegerField(default=0)),
                ("safe_error_code", models.CharField(blank=True, max_length=120)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="task_outbox_rows",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["created_at", "id"],
                "indexes": [
                    models.Index(
                        fields=[
                            "organization",
                            "lane",
                            "status",
                            "-outbox_priority",
                            "available_at",
                            "created_at",
                            "id",
                        ],
                        name="taskout_due_tenant_lane_idx",
                    ),
                    models.Index(
                        fields=["organization", "status", "lease_expires_at"],
                        name="taskout_lease_tenant_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization", "request_hash"),
                        name="taskout_unique_org_request",
                    ),
                    models.CheckConstraint(
                        check=models.Q(("attempt_count__gte", 0)),
                        name="taskout_attempt_nonnegative",
                    ),
                    models.CheckConstraint(
                        check=models.Q(
                            models.Q(("status", "running"), _negated=True),
                            ("lease_expires_at__isnull", False),
                            _connector="OR",
                        ),
                        name="taskout_running_has_lease",
                    ),
                    models.CheckConstraint(
                        check=models.Q(
                            (
                                "lane__in",
                                [
                                    "interactive",
                                    "default-batch",
                                    "heavy-render",
                                    "crm-io",
                                    "email-io",
                                    "beat-fanout",
                                ],
                            )
                        ),
                        name="taskout_lane_valid",
                    ),
                    models.CheckConstraint(
                        check=models.Q(
                            (
                                "status__in",
                                [
                                    "pending",
                                    "released",
                                    "running",
                                    "retry_pending",
                                    "done",
                                    "poisoned",
                                    "cancelled",
                                    "archived",
                                ],
                            )
                        ),
                        name="taskout_status_valid",
                    ),
                ],
            },
            managers=[
                ("all_objects", models.Manager()),
            ],
        ),
        migrations.RunPython(_install_postgres_guards, _remove_postgres_guards),
    ]
