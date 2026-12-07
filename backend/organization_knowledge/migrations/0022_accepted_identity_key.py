"""Insert-only catalog identity key, one row per accepted revision.

Additive only: one new table and disjoint ordinary/overflow partial indexes. The catalog's identity key reads the
projection through a subquery, so it cannot be an index expression, and the revision
table is append-only by trigger, so it cannot be a stored column there. This table
holds the key instead, keyed by the revision it describes, and ships forced strict RLS
and the immutable-history trigger like the Company Brain tables of 0018 and 0020.

The table is created empty, so building its index here takes no meaningful time and
holds nothing. The existing revisions are backfilled by 0023, in bounded batches.
"""

import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models
from django.db.models.lookups import GreaterThan, LessThanOrEqual

APPEND_ONLY_TABLES = ("organization_knowledge_acceptedknowledgeidentitykey",)


def apply_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    statements = []
    for table in APPEND_ONLY_TABLES:
        policy = f"{table}_strict_tenant_isolation"
        statements.append(f"""
ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;
ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{policy}" ON "{table}";
CREATE POLICY "{policy}" ON "{table}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
DROP TRIGGER IF EXISTS "{table}_immutable_history" ON "{table}";
CREATE TRIGGER "{table}_immutable_history"
  BEFORE UPDATE OR DELETE ON "{table}"
  FOR EACH ROW EXECUTE FUNCTION organization_knowledge_reject_history_mutation();
""")
    schema_editor.execute("\n".join(statements))


def reverse_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    statements = []
    for table in APPEND_ONLY_TABLES:
        policy = f"{table}_strict_tenant_isolation"
        statements.append(f"""
DROP TRIGGER IF EXISTS "{table}_immutable_history" ON "{table}";
DROP POLICY IF EXISTS "{policy}" ON "{table}";
ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY;
ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY;
""")
    schema_editor.execute("\n".join(statements))


class Migration(migrations.Migration):

    dependencies = [
        ("organization_knowledge", "0021_brain_revision_reason"),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="AcceptedKnowledgeIdentityKey",
            fields=[
                (
                    "revision",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="identity_key_row",
                        serialize=False,
                        to="organization_knowledge.acceptedknowledgerevision",
                    ),
                ),
                ("identity_key", models.TextField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="accepted_knowledge_identity_keys",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["organization", "identity_key", "revision"],
                        name="ok_identity_key_scan_idx",
                        condition=models.Q(
                            LessThanOrEqual(
                                models.Func(
                                    "identity_key",
                                    function="octet_length",
                                    output_field=models.IntegerField(),
                                ),
                                models.Value(2000),
                            )
                        ),
                    ),
                    models.Index(
                        fields=["organization", "revision"],
                        name="ok_identity_key_overflow_idx",
                        condition=models.Q(
                            GreaterThan(
                                models.Func(
                                    "identity_key",
                                    function="octet_length",
                                    output_field=models.IntegerField(),
                                ),
                                models.Value(2000),
                            )
                        ),
                    ),
                ],
            },
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.RunPython(apply_security, reverse_security),
    ]
