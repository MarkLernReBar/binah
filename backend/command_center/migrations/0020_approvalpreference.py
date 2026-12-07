import uuid

import django.db.models.deletion
from django.db import migrations, models


def _enable_rls_sql(table_name: str) -> str:
    policy_name = f"{table_name}_strict_tenant_isolation"
    return f"""
ALTER TABLE "{table_name}" ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{policy_name}" ON "{table_name}";
CREATE POLICY "{policy_name}" ON "{table_name}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
"""


def _disable_rls_sql(table_name: str) -> str:
    policy_name = f"{table_name}_strict_tenant_isolation"
    return f"""
DROP POLICY IF EXISTS "{policy_name}" ON "{table_name}";
ALTER TABLE "{table_name}" DISABLE ROW LEVEL SECURITY;
"""


class Migration(migrations.Migration):
    """Add the remembered Always approve grant and its tenant-isolation policy.

    Class B (unforced_fail_closed): ENABLE plus a bare-equality fail-closed
    USING/WITH CHECK predicate with no unset-GUC escape and no FORCE, per the
    operator ruling of 2026-09-01. The table enters the generated
    DECLARED_UNFORCED_FAIL_CLOSED_TABLES membership on regeneration.
    """

    dependencies = [
        ("command_center", "0019_capability_invocation_segmented_lease"),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="ApprovalPreference",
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
                (
                    "created_at",
                    models.DateTimeField(auto_now_add=True, db_index=True),
                ),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "principal_subject",
                    models.CharField(db_index=True, max_length=255),
                ),
                ("action_key", models.CharField(db_index=True, max_length=255)),
                (
                    "decision",
                    models.CharField(
                        choices=[("always_approve", "Always approve")],
                        default="always_approve",
                        max_length=20,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_approval_preferences",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization", "principal_subject", "action_key"),
                        name="cc_approval_preference_scope_uniq",
                    )
                ],
            },
        ),
        migrations.RunSQL(
            sql=_enable_rls_sql("command_center_approvalpreference"),
            reverse_sql=_disable_rls_sql("command_center_approvalpreference"),
        ),
    ]
