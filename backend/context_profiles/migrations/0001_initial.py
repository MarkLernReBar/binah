"""Initial Context Profile schema.

REBASED, NOT REWRITTEN
----------------------
The source's ``0001_initial`` was a state-only move: the table already existed as
``ai_learning_context_profile`` and the migration only transferred ownership to
this app (``SeparateDatabaseAndState``, ``database_operations=[]``, dependency on
``ai_learning.0008_contextprofile``). Neither applies here. This tree has no
``ai_learning`` app and no pre-existing table, so the operation is a real
``CreateModel`` and the only dependencies are the ones this tree actually has:
the pinned ``users.0001_initial`` migration that defines ``Organization`` and the
swappable auth user the audit columns point at.

TWO DELIBERATE DIFFERENCES FROM THE SOURCE'S 0001, EACH STATED
--------------------------------------------------------------
* ``db_table`` is Django's default. The source pinned
  ``ai_learning_context_profile`` so an existing database kept stable storage
  through a v2 -> v3 move; there is no such database here, and a table named
  after an absent app is a trap rather than a compatibility surface.
* The index names are this table's own (``context_profile_*``) rather than the
  source's truncated ``ai_learning_*`` names Django derived from the old table.
  They name the same four access paths, in the same order, with the same
  uniqueness constraint.

The remaining migrations in this chain are carried forward unchanged in
substance -- see ``0002`` through ``0006``. They describe contract fields and
repair passes whose post-state is the schema this 0001 plus the model file
produce together.
"""

import uuid

import django.db.models.deletion
import django.db.models.manager
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="ContextProfile",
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
                ("name", models.CharField(max_length=160)),
                ("slug", models.SlugField(max_length=180)),
                ("description", models.TextField(blank=True)),
                (
                    "profile_type",
                    models.CharField(
                        choices=[
                            ("motion", "Motion"),
                            ("offering", "Offering"),
                            ("brand", "Brand"),
                            ("segment", "Segment"),
                            ("persona", "Persona"),
                            ("general", "General"),
                        ],
                        default="general",
                        max_length=32,
                    ),
                ),
                (
                    "applies_to_surfaces",
                    models.JSONField(
                        blank=True,
                        default=list,
                        help_text=(
                            "Agent surfaces this profile can guide, e.g. "
                            "sequence_builder/content_generation."
                        ),
                    ),
                ),
                ("instructions", models.TextField(blank=True)),
                ("constraints", models.JSONField(blank=True, default=dict)),
                ("source_overrides", models.JSONField(blank=True, default=dict)),
                ("metadata", models.JSONField(blank=True, default=dict)),
                ("is_default", models.BooleanField(default=False)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="created_context_profiles",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="context_profiles",
                        to="users.organization",
                    ),
                ),
                (
                    "updated_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="updated_context_profiles",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ["-is_default", "name"],
                "indexes": [
                    models.Index(
                        fields=["organization", "slug"],
                        name="ctxprof_org_slug_idx",
                    ),
                    models.Index(
                        fields=["organization", "is_default"],
                        name="ctxprof_org_default_idx",
                    ),
                    models.Index(
                        fields=["organization", "is_active"],
                        name="ctxprof_org_active_idx",
                    ),
                    models.Index(
                        fields=["profile_type"],
                        name="ctxprof_type_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization", "slug"),
                        name="unique_context_profile_slug_per_org",
                    ),
                ],
            },
            # The manager pair this tree composes at runtime
            # (``tenancy.scoping.register_organization_scoped_managers``): the
            # unscoped ``all_objects`` is contributed first and the scoped
            # ``objects`` replaces the default, which is why ``all_objects`` --
            # not ``objects`` -- is what the migration state records. Declaring
            # it here is what keeps the model state and the migration state in
            # agreement; the source instead added it in a later
            # ``AlterModelManagers`` operation, before its own runtime
            # projection existed.
            managers=[
                ("all_objects", django.db.models.manager.Manager()),
            ],
        ),
    ]
