"""Add the Company Brain model (phase 1) and backfill it from accepted knowledge.

Additive only: five new tables, a backfill that only reads the accepted-knowledge
rows, and no destructive step -- nothing is dropped, altered, or rewritten.

* ``BrainPage`` is the readable page (typed from the spec's eleven-type registry,
  status accepted / proposed / open, as-of date, author kind). ``BrainClaim``
  carries text, source, observed date and an optional confidence. ``BrainFactValue``
  (versioned) and ``BrainBeliefEvent`` (evidence, fact, action, outcome) are
  append-only. ``BrainLink`` records anchor text between two pages.
* BACKFILL: every active ``AcceptedKnowledgeProjection`` with a current revision
  gains one accepted page (soft ``source_projection_id``) and one claim copied from
  its current revision (soft ``source_revision_id``). Projections whose object type
  is ``fact`` also gain one fact value per accepted revision. Re-running is a no-op:
  identity is the soft projection / revision id. Confidence is never invented.
* SECURITY (PostgreSQL only): every table ships ENABLE + FORCE ROW LEVEL SECURITY with
  the strict ``app.org_id`` policy, and the two append-only tables the immutable
  history trigger. The backfill binds ``app.org_id`` per organization, because the
  accepted-knowledge tables it reads are themselves FORCE-RLS.
"""

import django.db.models.deletion
import django.db.models.manager
import re
import uuid

from django.db import migrations, models

APPEND_ONLY_TABLES = (
    "organization_knowledge_brainfactvalue",
    "organization_knowledge_brainbeliefevent",
)
ALL_TABLES = APPEND_ONLY_TABLES + (
    "organization_knowledge_brainpage",
    "organization_knowledge_brainclaim",
    "organization_knowledge_brainlink",
)

PAGE_TYPES = frozenset(
    "index company segment account person concept fact play outcome source agent".split()
)
STATEMENT_KEYS = ("text", "summary", "statement", "value")
NAME_KEYS = ("name", "title")
STATEMENT_LIMIT = 500
AUTHOR_KIND_BY_AUTHORITY = {
    "human": "member",
    "deterministic_policy": "system",
    "domain_module": "agent",
}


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
    schema_editor.execute("\n".join(statements))


def reverse_security(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    statements = []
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


def _statement(payload):
    if isinstance(payload, dict):
        for key in STATEMENT_KEYS:
            value = payload.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value).strip()[:STATEMENT_LIMIT]
    return ""


def _title(payload, subject_ref):
    if isinstance(payload, dict):
        for key in NAME_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:255]
    raw = re.sub(r"^entity:[^:]+:", "", str(subject_ref or "")).strip()
    words = re.sub(r"[_:\-]+", " ", raw).strip()
    return words.title()[:255] or "Untitled"


def _slug(object_type, subject_ref, projection_id):
    base = re.sub(r"[^a-z0-9]+", "-", f"{object_type}-{subject_ref}".lower()).strip("-")
    return f"{(base or 'page')[:180]}-{projection_id.hex[:8]}"


def _source_ref(revision):
    source = revision.candidate.source_revision.knowledge_object
    return f"{source.provider_key}:{source.source_ref}"[:512]


def _bind_org(schema_editor, organization_id):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT set_config('app.org_id', %s, true)", [str(organization_id)])


def backfill_brain_pages(apps, schema_editor):
    organization_model = apps.get_model("users", "Organization")
    projection_model = apps.get_model("organization_knowledge", "AcceptedKnowledgeProjection")
    revision_model = apps.get_model("organization_knowledge", "AcceptedKnowledgeRevision")
    page_model = apps.get_model("organization_knowledge", "BrainPage")
    claim_model = apps.get_model("organization_knowledge", "BrainClaim")
    value_model = apps.get_model("organization_knowledge", "BrainFactValue")
    for organization_id in list(organization_model._default_manager.values_list("id", flat=True)):
        _bind_org(schema_editor, organization_id)
        projections = projection_model._default_manager.filter(
            organization_id=organization_id,
            status="active",
            current_revision_id__isnull=False,
        ).order_by("created_at", "id")
        for projection in projections:
            if page_model._default_manager.filter(
                organization_id=organization_id, source_projection_id=projection.id
            ).exists():
                continue
            current = (
                revision_model._default_manager.filter(
                    organization_id=organization_id, id=projection.current_revision_id
                )
                .select_related("candidate__source_revision__knowledge_object")
                .first()
            )
            if current is None:
                continue
            page_type = (
                projection.object_type if projection.object_type in PAGE_TYPES else "concept"
            )
            page = page_model._default_manager.create(
                organization_id=organization_id,
                page_type=page_type,
                title=_title(current.payload, projection.subject_ref),
                slug=_slug(projection.object_type, projection.subject_ref, projection.id),
                body="",
                status="accepted",
                as_of=current.as_of,
                author_kind=AUTHOR_KIND_BY_AUTHORITY.get(current.authority_type, "agent"),
                author_ref=current.authority_key[:255],
                source_projection_id=projection.id,
            )
            text = _statement(current.payload)
            if text:
                claim_model._default_manager.create(
                    organization_id=organization_id,
                    page=page,
                    text=text,
                    source_ref=_source_ref(current),
                    observed_at=current.as_of,
                    confidence="",
                    source_revision_id=current.id,
                )
            if page_type != "fact":
                continue
            history = (
                revision_model._default_manager.filter(
                    organization_id=organization_id, projection_id=projection.id
                )
                .order_by("revision_number")
            )
            for revision in history:
                value = _statement(revision.payload)
                if value:
                    value_model._default_manager.create(
                        organization_id=organization_id,
                        page=page,
                        version=revision.revision_number,
                        value=value,
                        as_of=revision.as_of,
                    )
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("SELECT set_config('app.org_id', '', true)")


def reverse_backfill(apps, schema_editor):
    """Backfilled rows are inert copies; the tables are dropped with their models."""


class Migration(migrations.Migration):

    dependencies = [
        ('organization_knowledge', '0017_article_context_text_index'),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name='BrainPage',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('page_type', models.CharField(choices=[('index', 'Index'), ('company', 'Company'), ('segment', 'Segment'), ('account', 'Account'), ('person', 'Person'), ('concept', 'Concept'), ('fact', 'Fact'), ('play', 'Play'), ('outcome', 'Outcome'), ('source', 'Source'), ('agent', 'Agent')], max_length=20)),
                ('title', models.CharField(max_length=255)),
                ('slug', models.CharField(max_length=200)),
                ('body', models.TextField(blank=True, default='')),
                ('status', models.CharField(choices=[('accepted', 'Accepted'), ('proposed', 'Proposed'), ('open', 'Open')], default='proposed', max_length=20)),
                ('as_of', models.DateTimeField()),
                ('author_kind', models.CharField(choices=[('agent', 'Agent'), ('member', 'Member'), ('system', 'System')], max_length=20)),
                ('author_ref', models.CharField(blank=True, max_length=255)),
                ('source_projection_id', models.UUIDField(blank=True, null=True)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='brain_pages', to='users.organization')),
            ],
            options={
                'ordering': ['page_type', 'slug', 'id'],
            },
            managers=[
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name='BrainLink',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('anchor_text', models.CharField(max_length=255)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='brain_links', to='users.organization')),
                ('source_page', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='outgoing_links', to='organization_knowledge.brainpage')),
                ('target_page', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='incoming_links', to='organization_knowledge.brainpage')),
            ],
            options={
                'ordering': ['source_page', 'target_page', 'anchor_text'],
            },
            managers=[
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name='BrainFactValue',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('version', models.PositiveIntegerField()),
                ('value', models.TextField()),
                ('as_of', models.DateTimeField()),
                ('rationale', models.TextField(blank=True, default='')),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='brain_fact_values', to='users.organization')),
                ('page', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='fact_values', to='organization_knowledge.brainpage')),
            ],
            options={
                'ordering': ['page', 'version'],
            },
            managers=[
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name='BrainClaim',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('text', models.TextField()),
                ('source_ref', models.CharField(max_length=512)),
                ('observed_at', models.DateTimeField()),
                ('confidence', models.CharField(blank=True, choices=[('', 'Not assessed'), ('high', 'High'), ('medium', 'Medium'), ('low', 'Low')], default='', max_length=10)),
                ('source_revision_id', models.UUIDField(blank=True, null=True)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='brain_claims', to='users.organization')),
                ('page', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='claims', to='organization_knowledge.brainpage')),
            ],
            options={
                'ordering': ['page', 'observed_at', 'id'],
            },
            managers=[
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name='BrainBeliefEvent',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('sequence', models.PositiveIntegerField()),
                ('kind', models.CharField(choices=[('evidence', 'Evidence'), ('fact', 'Fact'), ('action', 'Action'), ('outcome', 'Outcome')], max_length=20)),
                ('summary', models.TextField()),
                ('ref', models.CharField(blank=True, max_length=512)),
                ('occurred_at', models.DateTimeField()),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='brain_belief_events', to='users.organization')),
                ('page', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='belief_events', to='organization_knowledge.brainpage')),
            ],
            options={
                'ordering': ['page', 'sequence'],
            },
            managers=[
                ('all_objects', django.db.models.manager.Manager()),
            ],
        ),
        migrations.AddIndex(
            model_name='brainpage',
            index=models.Index(fields=['organization', 'page_type', 'status'], name='ok_brain_page_state_idx'),
        ),
        migrations.AddConstraint(
            model_name='brainpage',
            constraint=models.UniqueConstraint(fields=('organization', 'slug'), name='ok_brain_page_slug_uniq'),
        ),
        migrations.AddConstraint(
            model_name='brainpage',
            constraint=models.UniqueConstraint(condition=models.Q(('source_projection_id__isnull', False)), fields=('organization', 'source_projection_id'), name='ok_brain_page_projection_uniq'),
        ),
        migrations.AddConstraint(
            model_name='brainpage',
            constraint=models.CheckConstraint(condition=models.Q(('page_type__in', ['account', 'agent', 'company', 'concept', 'fact', 'index', 'outcome', 'person', 'play', 'segment', 'source'])), name='ok_brain_page_type_valid'),
        ),
        migrations.AddConstraint(
            model_name='brainpage',
            constraint=models.CheckConstraint(condition=models.Q(('status__in', ['accepted', 'proposed', 'open'])), name='ok_brain_page_status_valid'),
        ),
        migrations.AddConstraint(
            model_name='brainpage',
            constraint=models.CheckConstraint(condition=models.Q(('author_kind__in', ['agent', 'member', 'system'])), name='ok_brain_page_author_kind_valid'),
        ),
        migrations.AddConstraint(
            model_name='brainpage',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('title', ''), _negated=True), models.Q(('slug', ''), _negated=True)), name='ok_brain_page_title_slug_nonempty'),
        ),
        migrations.AddIndex(
            model_name='brainlink',
            index=models.Index(fields=['organization', 'target_page'], name='ok_brain_link_target_idx'),
        ),
        migrations.AddConstraint(
            model_name='brainlink',
            constraint=models.UniqueConstraint(fields=('source_page', 'target_page', 'anchor_text'), name='ok_brain_link_identity_uniq'),
        ),
        migrations.AddConstraint(
            model_name='brainlink',
            constraint=models.CheckConstraint(condition=models.Q(('anchor_text', ''), _negated=True), name='ok_brain_link_anchor_nonempty'),
        ),
        migrations.AddIndex(
            model_name='brainfactvalue',
            index=models.Index(fields=['organization', 'page', '-version'], name='ok_brain_fact_value_idx'),
        ),
        migrations.AddConstraint(
            model_name='brainfactvalue',
            constraint=models.UniqueConstraint(fields=('page', 'version'), name='ok_brain_fact_value_version_uniq'),
        ),
        migrations.AddConstraint(
            model_name='brainfactvalue',
            constraint=models.CheckConstraint(condition=models.Q(('version__gte', 1)), name='ok_brain_fact_value_version_pos'),
        ),
        migrations.AddConstraint(
            model_name='brainfactvalue',
            constraint=models.CheckConstraint(condition=models.Q(('value', ''), _negated=True), name='ok_brain_fact_value_nonempty'),
        ),
        migrations.AddIndex(
            model_name='brainclaim',
            index=models.Index(fields=['organization', 'page', 'observed_at'], name='ok_brain_claim_page_idx'),
        ),
        migrations.AddConstraint(
            model_name='brainclaim',
            constraint=models.UniqueConstraint(condition=models.Q(('source_revision_id__isnull', False)), fields=('organization', 'source_revision_id'), name='ok_brain_claim_revision_uniq'),
        ),
        migrations.AddConstraint(
            model_name='brainclaim',
            constraint=models.CheckConstraint(condition=models.Q(('confidence__in', ['', 'high', 'medium', 'low'])), name='ok_brain_claim_confidence_valid'),
        ),
        migrations.AddConstraint(
            model_name='brainclaim',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('text', ''), _negated=True), models.Q(('source_ref', ''), _negated=True)), name='ok_brain_claim_text_source_nonempty'),
        ),
        migrations.AddIndex(
            model_name='brainbeliefevent',
            index=models.Index(fields=['organization', 'page', 'sequence'], name='ok_brain_belief_page_idx'),
        ),
        migrations.AddConstraint(
            model_name='brainbeliefevent',
            constraint=models.UniqueConstraint(fields=('page', 'sequence'), name='ok_brain_belief_sequence_uniq'),
        ),
        migrations.AddConstraint(
            model_name='brainbeliefevent',
            constraint=models.CheckConstraint(condition=models.Q(('kind__in', ['evidence', 'fact', 'action', 'outcome'])), name='ok_brain_belief_kind_valid'),
        ),
        migrations.AddConstraint(
            model_name='brainbeliefevent',
            constraint=models.CheckConstraint(condition=models.Q(('sequence__gte', 1)), name='ok_brain_belief_sequence_pos'),
        ),
        migrations.RunPython(apply_security, reverse_security),
        migrations.RunPython(backfill_brain_pages, reverse_backfill),
    ]
