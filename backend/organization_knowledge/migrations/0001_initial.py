import django.db.models.deletion
import django.db.models.manager
import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="KnowledgeObject",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("provider_key", models.CharField(max_length=120)),
                ("object_type", models.CharField(max_length=120)),
                ("source_ref", models.CharField(max_length=512)),
                (
                    "status",
                    models.CharField(
                        choices=[("active", "Active"), ("tombstoned", "Tombstoned")],
                        db_index=True,
                        default="active",
                        max_length=20,
                    ),
                ),
                ("current_revision_id", models.UUIDField(blank=True, db_index=True, null=True)),
                ("retention_until", models.DateTimeField(blank=True, db_index=True, null=True)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                ("deletion_reason", models.CharField(blank=True, max_length=255)),
                ("metadata", models.JSONField(blank=True, default=dict)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_objects",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["-updated_at", "id"],
            },
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name="KnowledgeRelationship",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("relationship_type", models.CharField(max_length=120)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_relationships",
                        to="users.organization",
                    ),
                ),
                (
                    "source_object",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="outgoing_knowledge_relationships",
                        to="organization_knowledge.knowledgeobject",
                    ),
                ),
                (
                    "target_object",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="incoming_knowledge_relationships",
                        to="organization_knowledge.knowledgeobject",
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
            name="KnowledgeRevision",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("revision_number", models.PositiveIntegerField()),
                ("payload", models.JSONField(default=dict)),
                ("content_hash", models.CharField(max_length=64)),
                ("request_hash", models.CharField(max_length=64)),
                ("idempotency_key", models.CharField(max_length=255)),
                ("observed_at", models.DateTimeField()),
                ("supersedes_revision_id", models.UUIDField(blank=True, null=True)),
                (
                    "knowledge_object",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="revisions",
                        to="organization_knowledge.knowledgeobject",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_revisions",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["knowledge_object_id", "revision_number"],
            },
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name="KnowledgeEvidence",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("source_type", models.CharField(max_length=120)),
                ("source_ref", models.CharField(max_length=512)),
                ("observed_at", models.DateTimeField()),
                ("locator", models.JSONField(blank=True, default=dict)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_evidence",
                        to="users.organization",
                    ),
                ),
                (
                    "revision",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="evidence",
                        to="organization_knowledge.knowledgerevision",
                    ),
                ),
            ],
            options={
                "ordering": ["observed_at", "id"],
            },
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name="KnowledgeTombstone",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("provider_key", models.CharField(max_length=120)),
                ("source_ref", models.CharField(max_length=512)),
                ("reason", models.CharField(max_length=255)),
                ("idempotency_key", models.CharField(max_length=255)),
                ("request_hash", models.CharField(max_length=64)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_tombstones",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at", "id"],
            },
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name="KnowledgeInvalidation",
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
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_invalidations",
                        to="users.organization",
                    ),
                ),
                (
                    "revision",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="invalidations",
                        to="organization_knowledge.knowledgerevision",
                    ),
                ),
                (
                    "tombstone",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="invalidations",
                        to="organization_knowledge.knowledgetombstone",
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
            name="KnowledgeAccessReceipt",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("request_id", models.CharField(max_length=255)),
                ("actor_id", models.CharField(max_length=255)),
                ("permission_scope", models.JSONField(default=list)),
                ("purpose", models.CharField(max_length=255)),
                ("operation", models.CharField(max_length=80)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("succeeded", "Succeeded"),
                            ("denied", "Denied"),
                            ("truncated", "Truncated"),
                            ("failed", "Failed"),
                        ],
                        max_length=20,
                    ),
                ),
                ("object_count", models.PositiveIntegerField(default=0)),
                ("latency_ms", models.PositiveIntegerField(default=0)),
                ("token_count", models.PositiveIntegerField(blank=True, null=True)),
                (
                    "cost_usd",
                    models.DecimalField(blank=True, decimal_places=6, max_digits=12, null=True),
                ),
                ("target_revision_id", models.UUIDField(blank=True, null=True)),
                ("target_tombstone_id", models.UUIDField(blank=True, null=True)),
                ("metadata", models.JSONField(blank=True, default=dict)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="knowledge_access_receipts",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at", "id"],
                "indexes": [
                    models.Index(
                        fields=["organization", "operation", "created_at"],
                        name="organizatio_organiz_008a4f_idx",
                    ),
                    models.Index(
                        fields=["organization", "status", "created_at"],
                        name="organizatio_organiz_69af0c_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization", "request_id"),
                        name="org_knowledge_receipt_request_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("request_id", ""), _negated=True),
                        name="org_knowledge_receipt_request_nonempty",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("actor_id", ""), _negated=True),
                        name="org_knowledge_receipt_actor_nonempty",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("purpose", ""), _negated=True),
                        name="org_knowledge_receipt_purpose_nonempty",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("operation", ""), _negated=True),
                        name="org_knowledge_receipt_operation_nonempty",
                    ),
                ],
            },
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.AddIndex(
            model_name="knowledgeobject",
            index=models.Index(
                fields=["organization", "provider_key", "source_ref"],
                name="organizatio_organiz_5c55a9_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgeobject",
            index=models.Index(
                fields=["organization", "object_type", "status"],
                name="organizatio_organiz_9de9f2_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgeobject",
            index=models.Index(
                fields=["organization", "retention_until"], name="organizatio_organiz_486b16_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeobject",
            constraint=models.UniqueConstraint(
                fields=("organization", "provider_key", "object_type", "source_ref"),
                name="org_knowledge_object_identity_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeobject",
            constraint=models.CheckConstraint(
                condition=models.Q(("provider_key", ""), _negated=True),
                name="org_knowledge_object_provider_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeobject",
            constraint=models.CheckConstraint(
                condition=models.Q(("object_type", ""), _negated=True),
                name="org_knowledge_object_type_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeobject",
            constraint=models.CheckConstraint(
                condition=models.Q(("source_ref", ""), _negated=True),
                name="org_knowledge_object_source_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeobject",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("deleted_at__isnull", True), ("status", "active")),
                    models.Q(("deleted_at__isnull", False), ("status", "tombstoned")),
                    _connector="OR",
                ),
                name="org_knowledge_object_status_deleted_consistent",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgerelationship",
            index=models.Index(
                fields=["organization", "source_object", "relationship_type"],
                name="organizatio_organiz_eef4da_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgerelationship",
            index=models.Index(
                fields=["organization", "target_object", "relationship_type"],
                name="organizatio_organiz_3155a8_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgerelationship",
            constraint=models.UniqueConstraint(
                fields=("organization", "source_object", "target_object", "relationship_type"),
                name="org_knowledge_relationship_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgerelationship",
            constraint=models.CheckConstraint(
                condition=models.Q(("relationship_type", ""), _negated=True),
                name="org_knowledge_relationship_type_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgerelationship",
            constraint=models.CheckConstraint(
                condition=models.Q(("source_object", models.F("target_object")), _negated=True),
                name="org_knowledge_relationship_not_self",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgerevision",
            index=models.Index(
                fields=["organization", "knowledge_object", "-revision_number"],
                name="organizatio_organiz_0dc58a_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgerevision",
            index=models.Index(
                fields=["organization", "observed_at"], name="organizatio_organiz_ff6235_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgerevision",
            constraint=models.UniqueConstraint(
                fields=("knowledge_object", "revision_number"),
                name="org_knowledge_revision_number_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgerevision",
            constraint=models.UniqueConstraint(
                fields=("organization", "idempotency_key"),
                name="org_knowledge_revision_idempotency_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgerevision",
            constraint=models.CheckConstraint(
                condition=models.Q(("revision_number__gte", 1)),
                name="org_knowledge_revision_number_positive",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgerevision",
            constraint=models.CheckConstraint(
                condition=models.Q(("idempotency_key", ""), _negated=True),
                name="org_knowledge_revision_idempotency_nonempty",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgeevidence",
            index=models.Index(
                fields=["organization", "revision", "observed_at"],
                name="organizatio_organiz_4d6bc3_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgeevidence",
            index=models.Index(
                fields=["organization", "source_type", "source_ref"],
                name="organizatio_organiz_0f39ad_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeevidence",
            constraint=models.UniqueConstraint(
                fields=("organization", "revision", "source_type", "source_ref"),
                name="org_knowledge_evidence_identity_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("source_type", ""), _negated=True),
                name="org_knowledge_evidence_type_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("source_ref", ""), _negated=True),
                name="org_knowledge_evidence_source_nonempty",
            ),
        ),
        migrations.AddIndex(
            model_name="knowledgetombstone",
            index=models.Index(
                fields=["organization", "provider_key", "source_ref"],
                name="organizatio_organiz_e8d84d_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgetombstone",
            constraint=models.UniqueConstraint(
                fields=("organization", "provider_key", "source_ref"),
                name="org_knowledge_tombstone_identity_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgetombstone",
            constraint=models.UniqueConstraint(
                fields=("organization", "idempotency_key"),
                name="org_knowledge_tombstone_idempotency_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgetombstone",
            constraint=models.CheckConstraint(
                condition=models.Q(("provider_key", ""), _negated=True),
                name="org_knowledge_tombstone_provider_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgetombstone",
            constraint=models.CheckConstraint(
                condition=models.Q(("source_ref", ""), _negated=True),
                name="org_knowledge_tombstone_source_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="knowledgeinvalidation",
            constraint=models.UniqueConstraint(
                fields=("organization", "tombstone", "revision"),
                name="org_knowledge_invalidation_uniq",
            ),
        ),
    ]
