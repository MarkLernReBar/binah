import django.db.models.deletion
import django.db.models.manager
import uuid
from django.db import migrations, models


TABLE = "organization_knowledge_knowledgecandidateinput"


def apply_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(f"""
ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY;
ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY;
CREATE POLICY ok_candidate_input_tenant ON {TABLE}
USING (organization_id::text = current_setting('app.org_id', true))
WITH CHECK (organization_id::text = current_setting('app.org_id', true));
CREATE TRIGGER ok_candidate_input_immutable BEFORE UPDATE OR DELETE ON {TABLE}
FOR EACH ROW EXECUTE FUNCTION organization_knowledge_reject_history_mutation();
CREATE FUNCTION organization_knowledge_validate_candidate_input() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM organization_knowledge_knowledgecandidate c,
      organization_knowledge_acceptedknowledgerevision r,
      organization_knowledge_knowledgecandidate source
    WHERE c.id = NEW.candidate_id AND r.id = NEW.accepted_revision_id
      AND source.id = r.candidate_id
      AND c.organization_id = NEW.organization_id AND r.organization_id = NEW.organization_id
      AND source.organization_id = NEW.organization_id
      AND r.candidate_hash = NEW.integrity_hash
      AND source.compiler_key <> 'organization_knowledge_reflection'
  ) THEN
    RAISE EXCEPTION 'invalid reflection input lineage' USING ERRCODE = '23514';
  END IF;
  IF EXISTS (SELECT 1 FROM organization_knowledge_acceptedknowledgerevision
             WHERE candidate_id = NEW.candidate_id) THEN
    RAISE EXCEPTION 'published candidate inputs are sealed' USING ERRCODE = '55006';
  END IF;
  RETURN NEW;
END; $$;
CREATE TRIGGER ok_candidate_input_lineage BEFORE INSERT ON {TABLE}
FOR EACH ROW EXECUTE FUNCTION organization_knowledge_validate_candidate_input();
""")


def reverse_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(f"""
DROP TRIGGER ok_candidate_input_lineage ON {TABLE};
DROP TRIGGER ok_candidate_input_immutable ON {TABLE};
DROP FUNCTION organization_knowledge_validate_candidate_input();
DROP POLICY ok_candidate_input_tenant ON {TABLE};
ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY;
ALTER TABLE {TABLE} DISABLE ROW LEVEL SECURITY;
""")


class Migration(migrations.Migration):

    dependencies = [
        ("organization_knowledge", "0008_knowledge_access_grant_assignment"),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="KnowledgeCandidateInput",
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
                    "role",
                    models.CharField(
                        choices=[("supporting", "Supporting"), ("opposing", "Opposing")],
                        max_length=12,
                    ),
                ),
                ("position", models.PositiveSmallIntegerField()),
                ("integrity_hash", models.CharField(max_length=64)),
                (
                    "accepted_revision",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="organization_knowledge.acceptedknowledgerevision",
                    ),
                ),
                (
                    "candidate",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="inputs",
                        to="organization_knowledge.knowledgecandidate",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="users.organization"
                    ),
                ),
            ],
            options={
                "ordering": ["position", "id"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("candidate", "accepted_revision"),
                        name="ok_candidate_input_revision_uniq",
                    ),
                    models.UniqueConstraint(
                        fields=("candidate", "position"), name="ok_candidate_input_position_uniq"
                    ),
                ],
            },
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.RunPython(apply_security, reverse_security),
    ]
