"""Build the workspace read's indexes without blocking knowledge writes.

Four additive indexes, each justified by a statement the workspace read runs
against a 5,674-claim, 131,731-receipt organization:

* ``ok_receipt_served_claims_gin`` -- the usage read's array overlap on
  ``served_claim_ids`` (migration 0031). Without it the read walks and parses
  every receipt: 7,663 ms on staging, unbounded.
* ``ok_projection_active_scope_idx`` -- the authorization predicate, the
  population count and the revision-set hash read only these columns, and the
  table's ``search_document`` is wide; the same statement cost 2.1-4.2 s and is
  evaluated several times per request.
* ``ok_projection_inactive_idx`` -- ``_inactive_evolution`` reads exactly
  this slice newest-first; without it the statement scans and sorts the whole
  table (2,076 ms).
* ``ok_receipt_pending_idx`` -- the reader's rolling-deploy branch selects the
  receipts whose derived ids are still NULL; the partial index keeps that an
  index scan, and it holds no entries once the backfill has finished.

``CREATE INDEX CONCURRENTLY`` in an ``atomic = False`` migration: a plain build
takes a SHARE lock that blocks every knowledge write for its duration on tables
that take every write, and the receipts table is never pruned, so its build
window only grows. ``VendorSafeAddIndexConcurrently`` keeps a sqlite migration
graph replay working (the same helper ``licensing/0003`` carries).

Reversing drops each index concurrently on PostgreSQL. No data changes, so no
backfill, no RLS change and no model behaviour change.
"""

from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models
from django.db.models import Q


class VendorSafeAddIndexConcurrently(AddIndexConcurrently):
    """Keep PostgreSQL non-blocking while preserving SQLite migration parity."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            return super().database_forwards(app_label, schema_editor, from_state, to_state)
        return migrations.AddIndex.database_forwards(
            self, app_label, schema_editor, from_state, to_state
        )

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            return super().database_backwards(app_label, schema_editor, from_state, to_state)
        return migrations.AddIndex.database_backwards(
            self, app_label, schema_editor, from_state, to_state
        )


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ("organization_knowledge", "0032_backfill_receipt_served_claim_ids"),
    ]

    operations = [
        VendorSafeAddIndexConcurrently(
            model_name="knowledgeaccessreceipt",
            index=GinIndex(
                fields=["served_claim_ids"],
                name="ok_receipt_served_claims_gin",
            ),
        ),
        VendorSafeAddIndexConcurrently(
            model_name="knowledgeaccessreceipt",
            index=models.Index(
                fields=["organization", "created_at"],
                name="ok_receipt_pending_idx",
                condition=Q(served_claim_ids__isnull=True),
            ),
        ),
        VendorSafeAddIndexConcurrently(
            model_name="acceptedknowledgeprojection",
            index=models.Index(
                fields=["organization"],
                include=[
                    "id",
                    "current_revision_id",
                    "object_type",
                    "subject_ref",
                    "publisher_key",
                    "required_access_grants",
                ],
                name="ok_projection_active_scope_idx",
                condition=Q(status="active"),
            ),
        ),
        VendorSafeAddIndexConcurrently(
            model_name="acceptedknowledgeprojection",
            index=models.Index(
                fields=["organization", "-updated_at"],
                name="ok_projection_inactive_idx",
                condition=Q(
                    required_access_grants=[], status__in=["retracted", "invalidated"]
                ),
            ),
        ),
    ]
