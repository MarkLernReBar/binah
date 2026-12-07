"""Additive: revision reason and proposed page edits (Brain revision semantics).

Adds ``BrainPageRevision.reason`` (default empty) and the ``BrainPageEdit`` table
(strict forced RLS). Nothing is altered or dropped.
"""

import django.db.models.deletion
import django.db.models.manager
import uuid
from django.db import migrations, models


TABLE = "organization_knowledge_brainpageedit"


def apply_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    policy = f"{TABLE}_strict_tenant_isolation"
    schema_editor.execute(f"""
ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY;
ALTER TABLE "{TABLE}" FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "{policy}" ON "{TABLE}";
CREATE POLICY "{policy}" ON "{TABLE}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
""")


def reverse_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    policy = f"{TABLE}_strict_tenant_isolation"
    schema_editor.execute(f"""
DROP POLICY IF EXISTS "{policy}" ON "{TABLE}";
ALTER TABLE "{TABLE}" NO FORCE ROW LEVEL SECURITY;
ALTER TABLE "{TABLE}" DISABLE ROW LEVEL SECURITY;
""")


class Migration(migrations.Migration):

    dependencies = [
        ('organization_knowledge', '0020_brain_review_queue'),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name='brainpagerevision',
            name='reason',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.CreateModel(
            name='BrainPageEdit',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('title', models.CharField(max_length=255)),
                ('body', models.TextField(blank=True, default='')),
                ('reason', models.TextField()),
                ('proposed_by', models.CharField(max_length=255)),
                ('base_version', models.PositiveIntegerField()),
                ('status', models.CharField(choices=[('proposed', 'Proposed'), ('accepted', 'Accepted'), ('dismissed', 'Dismissed')], default='proposed', max_length=20)),
                ('decided_by', models.CharField(blank=True, default='', max_length=255)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='brain_page_edits', to='users.organization')),
                ('page', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='edits', to='organization_knowledge.brainpage')),
                ('revision', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='source_edits', to='organization_knowledge.brainpagerevision')),
            ],
            options={
                'ordering': ['created_at', 'id'],
                'indexes': [models.Index(fields=['organization', 'page', 'status'], name='ok_brain_page_edit_idx')],
                'constraints': [models.CheckConstraint(condition=models.Q(('status__in', ['proposed', 'accepted', 'dismissed'])), name='ok_brain_page_edit_status_valid'), models.CheckConstraint(condition=models.Q(models.Q(('title', ''), _negated=True), models.Q(('reason', ''), _negated=True), models.Q(('proposed_by', ''), _negated=True)), name='ok_brain_page_edit_fields_nonempty')],
            },
            managers=[
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
        migrations.RunPython(apply_security, reverse_security),
    ]
