"""Add the nightly-consolidation proposal, decision, and usage-rollup tables.

Additive only: three new tables, no backfill, no destructive step, and every
security statement is guarded on PostgreSQL exactly like the graph-snapshot
migration. All three tables ship their fail-closed tenant-isolation policy in
this same migration: ENABLE plus FORCE ROW LEVEL SECURITY with a bare-equality
USING and WITH CHECK on ``app.org_id``, under the strict policy name the G10
census recognizes.

The two append-only tables (proposal, decision) carry the immutable-history
trigger through the existing ``organization_knowledge_reject_history_mutation``
function, and the decision table carries a cross-org link-validation trigger for
its one real foreign key (proposal). The proposal table's target ids are soft
UUID references with no FK, on the graph-snapshot read-model reasoning: a
proposal keeps pointing at the claim it described even after that claim is later
retracted or superseded.

The usage rollup is a derived, rebuildable table in the graph-snapshot pattern
(replaced per day, no immutable-history trigger) so the nightly rebuild can
delete and rewrite its own partition.
"""

import django.db.models.deletion
import django.db.models.manager
import uuid
from django.db import migrations, models

APPEND_ONLY_TABLES = (
    "organization_knowledge_knowledgemaintenanceproposal",
    "organization_knowledge_knowledgemaintenancedecision",
)

DERIVED_TABLES = ("organization_knowledge_knowledgeclaimusagerollup",)

ALL_TABLES = APPEND_ONLY_TABLES + DERIVED_TABLES


DECISION_LINK_VALIDATION_FUNCTION = """
CREATE OR REPLACE FUNCTION organization_knowledge_validate_consolidation_links()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  linked_org uuid;
BEGIN
  SELECT organization_id INTO linked_org
    FROM organization_knowledge_knowledgemaintenanceproposal
   WHERE id = NEW.proposal_id;
  IF linked_org IS NULL OR linked_org <> NEW.organization_id THEN
    RAISE EXCEPTION 'Maintenance decision and proposal organizations must match'
      USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END;
$$;
"""


def apply_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    statements = []
    for table in ALL_TABLES:
        policy = f"{table}_strict_tenant_isolation"
        statements.append(f"""
ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;
ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{policy}" ON "{table}";
CREATE POLICY "{policy}" ON "{table}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
""")
    for table in APPEND_ONLY_TABLES:
        statements.append(f"""
DROP TRIGGER IF EXISTS "{table}_immutable_history" ON "{table}";
CREATE TRIGGER "{table}_immutable_history"
  BEFORE UPDATE OR DELETE ON "{table}"
  FOR EACH ROW EXECUTE FUNCTION organization_knowledge_reject_history_mutation();
""")
    statements.append(DECISION_LINK_VALIDATION_FUNCTION)
    statements.append("""
DROP TRIGGER IF EXISTS organization_knowledge_maintenance_decision_link_validation
  ON organization_knowledge_knowledgemaintenancedecision;
CREATE TRIGGER organization_knowledge_maintenance_decision_link_validation
  BEFORE INSERT ON organization_knowledge_knowledgemaintenancedecision
  FOR EACH ROW EXECUTE FUNCTION organization_knowledge_validate_consolidation_links();
""")
    schema_editor.execute("\n".join(statements))


def reverse_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    statements = [
        "DROP TRIGGER IF EXISTS organization_knowledge_maintenance_decision_link_validation"
        " ON organization_knowledge_knowledgemaintenancedecision;",
        "DROP FUNCTION IF EXISTS organization_knowledge_validate_consolidation_links();",
    ]
    for table in APPEND_ONLY_TABLES:
        statements.append(f'DROP TRIGGER IF EXISTS "{table}_immutable_history" ON "{table}";')
    for table in ALL_TABLES:
        policy = f"{table}_strict_tenant_isolation"
        statements.append(f"""
DROP POLICY IF EXISTS "{policy}" ON "{table}";
ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY;
ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY;
""")
    schema_editor.execute("\n".join(statements))


class Migration(migrations.Migration):

    dependencies = [
        ("organization_knowledge", "0015_action_node_cleanup_and_effect_backfill"),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="KnowledgeMaintenanceProposal",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "kind",
                    models.CharField(
                        choices=[("retire", "Retire"), ("merge", "Merge"), ("refresh", "Refresh")],
                        max_length=20,
                    ),
                ),
                ("target_projection_id", models.UUIDField()),
                ("target_revision_id", models.UUIDField()),
                ("merge_into_revision_id", models.UUIDField(blank=True, null=True)),
                ("target_key", models.CharField(max_length=255)),
                ("rationale", models.TextField()),
                ("judgment_receipt", models.JSONField(blank=True, default=dict)),
                ("run_day", models.DateField()),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_maintenance_proposals",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["run_day", "kind", "id"],
            },
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name="KnowledgeMaintenanceDecision",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "outcome",
                    models.CharField(
                        choices=[("actioned", "Actioned"), ("dismissed", "Dismissed")],
                        max_length=20,
                    ),
                ),
                ("actor_id", models.CharField(max_length=255)),
                ("receipt_ref", models.CharField(max_length=512)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_maintenance_decisions",
                        to="users.organization",
                    ),
                ),
                (
                    "proposal",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="decision",
                        to="organization_knowledge.knowledgemaintenanceproposal",
                    ),
                ),
            ],
            options={
                "ordering": ["created_at", "id"],
            },
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name="KnowledgeClaimUsageRollup",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("rollup_day", models.DateField(db_index=True)),
                ("claim_id", models.UUIDField()),
                ("projection_id", models.UUIDField(blank=True, null=True)),
                ("read_count", models.PositiveIntegerField(default=0)),
                ("operations", models.JSONField(blank=True, default=dict)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_claim_usage_rollups",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["rollup_day", "claim_id"],
                "indexes": [
                    models.Index(
                        fields=["organization", "projection_id", "rollup_day"],
                        name="okl_rollup_proj_idx",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization", "rollup_day", "claim_id"),
                        name="ok_claim_usage_rollup_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("read_count__gte", 1)),
                        name="ok_claim_usage_rollup_read_positive",
                    ),
                ],
            },
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.AddIndex(
            model_name="knowledgemaintenanceproposal",
            index=models.Index(
                fields=["organization", "run_day", "kind"], name="okl_proposal_run_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgemaintenanceproposal",
            index=models.Index(
                fields=["organization", "target_projection_id"], name="okl_proposal_target_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgemaintenanceproposal",
            constraint=models.UniqueConstraint(
                fields=("organization", "run_day", "kind", "target_key"),
                name="ok_maintenance_proposal_run_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgemaintenanceproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind__in", ["retire", "merge", "refresh"])),
                name="ok_maintenance_proposal_kind_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgemaintenanceproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(("rationale", ""), _negated=True),
                name="ok_maintenance_proposal_rationale_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgemaintenanceproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("kind", "merge"), ("merge_into_revision_id__isnull", False)),
                    ("kind__in", ["retire", "refresh"]),
                    _connector="OR",
                ),
                name="ok_maintenance_proposal_merge_target_consistent",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgemaintenancedecision",
            index=models.Index(fields=["organization", "created_at"], name="okl_decision_run_idx"),
        ),
        migrations.AddConstraint(
            model_name="knowledgemaintenancedecision",
            constraint=models.CheckConstraint(
                condition=models.Q(("outcome__in", ["actioned", "dismissed"])),
                name="ok_maintenance_decision_outcome_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgemaintenancedecision",
            constraint=models.CheckConstraint(
                condition=models.Q(("actor_id", ""), _negated=True),
                name="ok_maintenance_decision_actor_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgemaintenancedecision",
            constraint=models.CheckConstraint(
                condition=models.Q(("receipt_ref", ""), _negated=True),
                name="ok_maintenance_decision_receipt_nonempty",
            ),
        ),
        migrations.RunPython(apply_security, reverse_security),
    ]
