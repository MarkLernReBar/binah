"""Add the derived graph snapshot read-model tables with strict RLS.

The snapshot tables are derived, rebuildable read models (ADR in
``docs/architecture/components/organization-knowledge.md``): rows are replaced
per run and hold no unique audit truth, so they deliberately carry NO
immutable-history trigger -- the trigger is what would make them
un-rebuildable. The append-only accepted tables remain the audit authority.

Each table ships its fail-closed tenant-isolation policy in this same
migration: ENABLE plus FORCE ROW LEVEL SECURITY with a bare-equality USING and
WITH CHECK on ``app.org_id``, under the strict policy name the G10 census
recognizes. The one-ready-snapshot-per-organization invariant is the partial
unique constraint below.
"""

import django.db.models.deletion
import django.db.models.manager
import uuid
from django.db import migrations, models


TABLES = (
    "organization_knowledge_knowledgegraphsnapshot",
    "organization_knowledge_knowledgegraphnode",
    "organization_knowledge_knowledgegraphedge",
)


def apply_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    statements = []
    for table in TABLES:
        policy = f"{table}_strict_tenant_isolation"
        statements.append(
            f"""
ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;
ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{policy}" ON "{table}";
CREATE POLICY "{policy}" ON "{table}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
"""
        )
    schema_editor.execute("\n".join(statements))


def reverse_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    statements = []
    for table in TABLES:
        policy = f"{table}_strict_tenant_isolation"
        statements.append(
            f"""
DROP POLICY IF EXISTS "{policy}" ON "{table}";
ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY;
ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY;
"""
        )
    schema_editor.execute("\n".join(statements))


class Migration(migrations.Migration):

    dependencies = [
        ('organization_knowledge', '0011_merge_20260920_0108'),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name='KnowledgeGraphSnapshot',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('snapshot_day', models.DateField()),
                ('status', models.CharField(choices=[('building', 'Building'), ('ready', 'Ready'), ('failed', 'Failed')], db_index=True, default='building', max_length=20)),
                ('node_count', models.PositiveIntegerField(default=0)),
                ('edge_count', models.PositiveIntegerField(default=0)),
                ('stats', models.JSONField(blank=True, default=dict)),
                ('built_at', models.DateTimeField(blank=True, null=True)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='knowledge_graph_snapshots', to='users.organization')),
            ],
            options={
                'ordering': ['-snapshot_day', 'id'],
            },
            managers=[
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name='KnowledgeGraphNode',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('node_kind', models.CharField(choices=[('concept', 'Concept'), ('entity', 'Entity')], max_length=20)),
                ('subject_key', models.CharField(max_length=700)),
                ('display_name', models.CharField(max_length=255)),
                ('cluster', models.CharField(max_length=120)),
                ('claim_count', models.PositiveIntegerField(default=0)),
                ('layout_hints', models.JSONField(blank=True, default=dict)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='knowledge_graph_nodes', to='users.organization')),
                ('snapshot', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='nodes', to='organization_knowledge.knowledgegraphsnapshot')),
            ],
            options={
                'ordering': ['node_kind', 'subject_key', 'id'],
            },
            managers=[
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name='KnowledgeGraphEdge',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('relationship_type', models.CharField(max_length=120)),
                ('evidence_revision_ref', models.UUIDField(blank=True, null=True)),
                ('weight', models.PositiveIntegerField(default=1)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='knowledge_graph_edges', to='users.organization')),
                ('source_node', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='outgoing_edges', to='organization_knowledge.knowledgegraphnode')),
                ('target_node', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='incoming_edges', to='organization_knowledge.knowledgegraphnode')),
                ('snapshot', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='edges', to='organization_knowledge.knowledgegraphsnapshot')),
            ],
            options={
                'ordering': ['relationship_type', 'source_node_id', 'target_node_id', 'id'],
            },
            managers=[
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
        migrations.AddIndex(
            model_name='knowledgegraphsnapshot',
            index=models.Index(fields=['organization', 'status', '-snapshot_day'], name='ok_graph_snapshot_state_idx'),
        ),
        migrations.AddConstraint(
            model_name='knowledgegraphsnapshot',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'ready')), fields=('organization',), name='ok_graph_snapshot_one_ready'),
        ),
        migrations.AddIndex(
            model_name='knowledgegraphnode',
            index=models.Index(fields=['organization', 'snapshot', 'node_kind'], name='ok_graph_node_kind_idx'),
        ),
        migrations.AddConstraint(
            model_name='knowledgegraphnode',
            constraint=models.UniqueConstraint(fields=('snapshot', 'node_kind', 'subject_key'), name='ok_graph_node_subject_uniq'),
        ),
        migrations.AddIndex(
            model_name='knowledgegraphedge',
            index=models.Index(fields=['organization', 'snapshot'], name='ok_graph_edge_snapshot_idx'),
        ),
        migrations.AddConstraint(
            model_name='knowledgegraphedge',
            constraint=models.UniqueConstraint(fields=('snapshot', 'source_node', 'target_node', 'relationship_type'), name='ok_graph_edge_uniq'),
        ),
        migrations.RunPython(apply_security, reverse_security),
    ]
