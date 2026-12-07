"""Review queue for the Company Brain: claim status, page revisions, decisions.

Additive only. ``BrainClaim.status`` is added (default proposed) and every claim
already sitting on an accepted page is marked accepted, because those pages were
accepted (or backfilled from accepted knowledge) before claims carried a status;
claims on proposed or open pages stay proposed. Two append-only tables are added:
``BrainPageRevision`` (one row per acceptance) and ``BrainReviewDecision`` (one row
per accept or dismiss). Both ship forced strict RLS and the immutable-history
trigger, like the Company Brain tables of 0018.
"""

import django.db.models.deletion
import django.db.models.manager
import uuid
from django.db import migrations, models

APPEND_ONLY_TABLES = (
    "organization_knowledge_brainpagerevision",
    "organization_knowledge_brainreviewdecision",
)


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


def accept_claims_on_accepted_pages(apps, schema_editor):
    organization_model = apps.get_model("users", "Organization")
    claim_model = apps.get_model("organization_knowledge", "BrainClaim")
    postgres = schema_editor.connection.vendor == "postgresql"
    for organization_id in list(organization_model._default_manager.values_list("id", flat=True)):
        if postgres:
            with schema_editor.connection.cursor() as cursor:
                cursor.execute("SELECT set_config('app.org_id', %s, true)", [str(organization_id)])
        claim_model._default_manager.filter(
            organization_id=organization_id, page__status="accepted"
        ).update(status="accepted")
    if postgres:
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("SELECT set_config('app.org_id', '', true)")


def reverse_claim_status(apps, schema_editor):
    """The status column is dropped with its field; nothing else to undo."""


class Migration(migrations.Migration):

    dependencies = [
        ('organization_knowledge', '0019_brain_page_folder'),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name='BrainPageRevision',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('version', models.PositiveIntegerField()),
                ('page_type', models.CharField(max_length=20)),
                ('title', models.CharField(max_length=255)),
                ('body', models.TextField(blank=True, default='')),
                ('as_of', models.DateTimeField()),
                ('claims', models.JSONField(blank=True, default=list)),
                ('accepted_by', models.CharField(max_length=255)),
            ],
            options={
                'ordering': ['page', 'version'],
            },
            managers=[
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name='BrainReviewDecision',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('outcome', models.CharField(choices=[('accepted', 'Accepted'), ('dismissed', 'Dismissed')], max_length=20)),
                ('actor_id', models.CharField(max_length=255)),
                ('reason', models.TextField(blank=True, default='')),
            ],
            options={
                'ordering': ['created_at', 'id'],
            },
            managers=[
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
        migrations.AddField(
            model_name='brainclaim',
            name='status',
            field=models.CharField(choices=[('accepted', 'Accepted'), ('proposed', 'Proposed')], default='proposed', max_length=20),
        ),
        migrations.AddIndex(
            model_name='brainclaim',
            index=models.Index(fields=['organization', 'status'], name='ok_brain_claim_status_idx'),
        ),
        migrations.AddConstraint(
            model_name='brainclaim',
            constraint=models.CheckConstraint(condition=models.Q(('status__in', ['accepted', 'proposed'])), name='ok_brain_claim_status_valid'),
        ),
        migrations.AddField(
            model_name='brainpagerevision',
            name='organization',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='brain_page_revisions', to='users.organization'),
        ),
        migrations.AddField(
            model_name='brainpagerevision',
            name='page',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='revisions', to='organization_knowledge.brainpage'),
        ),
        migrations.AddField(
            model_name='brainreviewdecision',
            name='claim',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='review_decisions', to='organization_knowledge.brainclaim'),
        ),
        migrations.AddField(
            model_name='brainreviewdecision',
            name='organization',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='brain_review_decisions', to='users.organization'),
        ),
        migrations.AddField(
            model_name='brainreviewdecision',
            name='page',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='review_decisions', to='organization_knowledge.brainpage'),
        ),
        migrations.AddField(
            model_name='brainreviewdecision',
            name='revision',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='review_decisions', to='organization_knowledge.brainpagerevision'),
        ),
        migrations.AddIndex(
            model_name='brainpagerevision',
            index=models.Index(fields=['organization', 'page', '-version'], name='ok_brain_page_revision_idx'),
        ),
        migrations.AddConstraint(
            model_name='brainpagerevision',
            constraint=models.UniqueConstraint(fields=('page', 'version'), name='ok_brain_page_revision_version_uniq'),
        ),
        migrations.AddConstraint(
            model_name='brainpagerevision',
            constraint=models.CheckConstraint(condition=models.Q(('version__gte', 1)), name='ok_brain_page_revision_version_pos'),
        ),
        migrations.AddConstraint(
            model_name='brainpagerevision',
            constraint=models.CheckConstraint(condition=models.Q(('accepted_by', ''), _negated=True), name='ok_brain_page_revision_actor_nonempty'),
        ),
        migrations.AddIndex(
            model_name='brainreviewdecision',
            index=models.Index(fields=['organization', 'created_at'], name='ok_brain_decision_org_idx'),
        ),
        migrations.AddConstraint(
            model_name='brainreviewdecision',
            constraint=models.UniqueConstraint(condition=models.Q(('claim__isnull', True)), fields=('page',), name='ok_brain_decision_page_uniq'),
        ),
        migrations.AddConstraint(
            model_name='brainreviewdecision',
            constraint=models.UniqueConstraint(condition=models.Q(('claim__isnull', False)), fields=('claim',), name='ok_brain_decision_claim_uniq'),
        ),
        migrations.AddConstraint(
            model_name='brainreviewdecision',
            constraint=models.CheckConstraint(condition=models.Q(('outcome__in', ['accepted', 'dismissed'])), name='ok_brain_decision_outcome_valid'),
        ),
        migrations.AddConstraint(
            model_name='brainreviewdecision',
            constraint=models.CheckConstraint(condition=models.Q(('actor_id', ''), _negated=True), name='ok_brain_decision_actor_nonempty'),
        ),
        migrations.AddConstraint(
            model_name='brainreviewdecision',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('outcome', 'dismissed'), ('revision__isnull', True)), models.Q(('outcome', 'accepted'), ('revision__isnull', False)), _connector='OR'), name='ok_brain_decision_revision_matches_outcome'),
        ),
        migrations.RunPython(apply_security, reverse_security),
        migrations.RunPython(accept_claims_on_accepted_pages, reverse_claim_status),
    ]
