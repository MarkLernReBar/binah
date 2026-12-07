"""Create EffectLedger (A6.9 PR 7.1) -- the effect-once uniqueness substrate.

Proves the ``(organization, effect_kind, effect_key)`` DB-level uniqueness
constraint exists. Nothing writes to this table yet -- see
``task_outbox/effect_ledger.py`` for the scope note.
"""

from __future__ import annotations

import uuid

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("task_outbox", "0005_globalopswork_payload_blank"),
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="EffectLedger",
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
                ("effect_kind", models.CharField(max_length=64)),
                ("effect_key", models.CharField(max_length=255)),
                ("receipt", models.JSONField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=models.deletion.CASCADE,
                        related_name="effect_ledger_rows",
                        to="users.organization",
                    ),
                ),
            ],
            options={
                "ordering": ["created_at", "id"],
            },
            managers=[
                ("all_objects", models.Manager()),
            ],
        ),
        migrations.AddConstraint(
            model_name="effectledger",
            constraint=models.UniqueConstraint(
                fields=("organization", "effect_kind", "effect_key"),
                name="effectledger_unique_org_kind_key",
            ),
        ),
    ]
