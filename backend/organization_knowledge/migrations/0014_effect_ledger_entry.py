"""Effect ledger entry (Ruling 2, 2026-09-27): actions citable by claims.

Adds ``KnowledgeEffectLedgerEntry`` -- the claim-citable projection of
``KnowledgeOutcomeObservation`` beside the knowledge graph. The table ships the
organization_knowledge strict family shape (Class A): ENABLE + FORCE ROW LEVEL
SECURITY, bare-equality fail-closed USING/WITH CHECK, ``<table>_strict_tenant_isolation``
policy, and the append-only history trigger. It is NOT the task_outbox effect-once
substrate; see ``backend/organization_knowledge/effect_ledger.py``.
"""

import uuid

import django.db.models.deletion
from django.db import migrations, models


TABLES = (
    ("organization_knowledge_knowledgeeffectledgerentry",),
)


def apply_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    statements = []
    for (table_name,) in TABLES:
        policy = f"{table_name}_strict_tenant_isolation"
        trigger_name = f"{table_name}_immutable_history"
        statements.append(
            f"""
ALTER TABLE "{table_name}" ENABLE ROW LEVEL SECURITY;
ALTER TABLE "{table_name}" FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{policy}" ON "{table_name}";
CREATE POLICY "{policy}" ON "{table_name}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
DROP TRIGGER IF EXISTS "{trigger_name}" ON "{table_name}";
CREATE TRIGGER "{trigger_name}"
  BEFORE UPDATE OR DELETE ON "{table_name}"
  FOR EACH ROW EXECUTE FUNCTION organization_knowledge_reject_history_mutation();
"""
        )
    schema_editor.execute("\n".join(statements))


def reverse_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    statements = []
    for (table_name,) in TABLES:
        policy = f"{table_name}_strict_tenant_isolation"
        trigger_name = f"{table_name}_immutable_history"
        statements.append(
            f"""
DROP TRIGGER IF EXISTS "{trigger_name}" ON "{table_name}";
DROP POLICY IF EXISTS "{policy}" ON "{table_name}";
ALTER TABLE "{table_name}" NO FORCE ROW LEVEL SECURITY;
ALTER TABLE "{table_name}" DISABLE ROW LEVEL SECURITY;
"""
        )
    schema_editor.execute("\n".join(statements))


class Migration(migrations.Migration):

    dependencies = [
        ("organization_knowledge", "0013_playbooks_and_motion_briefs"),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="KnowledgeEffectLedgerEntry",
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
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("label", models.CharField(max_length=160)),
                ("effect", models.CharField(max_length=512)),
                ("status", models.CharField(max_length=64)),
                ("mode", models.CharField(max_length=64)),
                ("actor_ref", models.CharField(max_length=255)),
                ("receipt_ref", models.CharField(max_length=512)),
                ("context_receipt_ref", models.CharField(blank=True, max_length=512)),
                ("subject_ref", models.CharField(max_length=512)),
                ("occurred_at", models.DateTimeField()),
                ("payload", models.JSONField(default=dict)),
                ("payload_hash", models.CharField(max_length=64)),
                ("idempotency_key", models.CharField(max_length=255)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_effect_ledger_entries",
                        to="users.organization",
                    ),
                ),
                (
                    "source_observation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="effect_ledger_entries",
                        to="organization_knowledge.knowledgeoutcomeobservation",
                    ),
                ),
            ],
            options={
                "ordering": ["-occurred_at", "-created_at", "id"],
            },
            managers=[
                ("all_objects", models.Manager()),
            ],
        ),
        migrations.AddConstraint(
            model_name="knowledgeeffectledgerentry",
            constraint=models.UniqueConstraint(
                fields=("organization", "idempotency_key"),
                name="org_knowledge_effect_idempotency_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgeeffectledgerentry",
            index=models.Index(
                fields=["organization", "receipt_ref"],
                name="ok_effect_receipt_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgeeffectledgerentry",
            index=models.Index(
                fields=["organization", "occurred_at"],
                name="ok_effect_occurred_idx",
            ),
        ),
        migrations.RunPython(apply_security, reverse_security),
    ]