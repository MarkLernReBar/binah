import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("command_center", "0005_integrationfieldmapping"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="FeatureFlag",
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
                ("flag_key", models.SlugField(db_index=True, max_length=120)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("enabled", "Enabled"),
                            ("disabled", "Disabled"),
                            ("draft", "Draft"),
                        ],
                        default="draft",
                        max_length=20,
                    ),
                ),
                (
                    "target_type",
                    models.CharField(
                        choices=[
                            ("global", "Global"),
                            ("module", "Module"),
                            ("engine", "Engine"),
                            ("surface", "Surface"),
                            ("agent", "Agent"),
                        ],
                        default="global",
                        max_length=20,
                    ),
                ),
                ("target_key", models.SlugField(blank=True, db_index=True, max_length=120)),
                ("config", models.JSONField(blank=True, default=dict)),
                ("reason", models.TextField(blank=True)),
                (
                    "configured_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="configured_command_center_feature_flags",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_feature_flags",
                        to="users.organization",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="command_center_feature_flags",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ["flag_key", "target_type", "target_key", "user_id"],
            },
        ),
        migrations.AddConstraint(
            model_name="featureflag",
            constraint=models.UniqueConstraint(
                condition=models.Q(user__isnull=True),
                fields=("organization", "flag_key", "target_type", "target_key"),
                name="command_center_feature_flag_org_default_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="featureflag",
            constraint=models.UniqueConstraint(
                condition=models.Q(user__isnull=False),
                fields=(
                    "organization",
                    "flag_key",
                    "target_type",
                    "target_key",
                    "user",
                ),
                name="command_center_feature_flag_user_override_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="featureflag",
            index=models.Index(
                fields=["organization", "flag_key", "status"],
                name="cc_feat_flag_status_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="featureflag",
            index=models.Index(
                fields=["organization", "target_type", "target_key"],
                name="cc_feat_flag_target_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="featureflag",
            index=models.Index(
                fields=["organization", "user", "status"],
                name="cc_feat_flag_user_idx",
            ),
        ),
    ]
