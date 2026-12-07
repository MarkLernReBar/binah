"""Index the top-1 outbox lookup one provider-health read performs.

The consuming statement is ``backend/ai_learning/interaction_knowledge.py``
(``interaction_memory_source_health``, owner surface ``brain_training``)::

    TaskOutbox.all_objects.filter(
        organization_id=<org>,
        task_name="ai_learning.process_pending_gong_transcripts",
    ).order_by("-created_at", "-id").first()

It is read by ``GET /api/v1/organization-knowledge/workspace/`` through the
provider-health registry (``organization_knowledge/registries.py``).
``task_outbox``'s existing indexes lead with ``organization`` but order by
``lane, status, priority, available_at`` or ``status, lease_expires_at``, so
neither can serve ``task_name`` equality plus ``created_at`` ordering: measured on
a 210,000-row replica carrying both real indexes, the statement plans as a bitmap
heap scan on the lease index, removes 27,958 rows by the ``task_name`` filter and
sorts them (8,799 buffers); with this index it is one index scan (4 buffers). On
staging the same statement cost 3,144 ms.

Why the whole key: ``created_at`` is ``auto_now_add`` and not unique, so the
``-id`` tiebreak the ORM emits needs a matching index suffix to stay ordered.
Why not a partial index on the task name: it would bind a ``brain_training``-owned
task name into ``core_platform`` DDL, and it would silently stop matching if that
task were renamed. The admitted fields of an outbox row are immutable, so this
costs one index entry per insert and never one per update.

``CREATE INDEX CONCURRENTLY`` in an ``atomic = False`` migration: ``task_outbox``
has no prune path, and with tenant routing off it holds every tenant's rows, so a
plain build's SHARE lock would block every admission and state transition for the
duration. ``VendorSafeAddIndexConcurrently`` is the helper ``licensing/0003``
already carries, so a sqlite migration graph replay still works.

Reversing drops the index concurrently. No data or query change; the model state gains exactly this one index entry.

THIS IS THE THIRD VERBATIM COPY OF ``VendorSafeAddIndexConcurrently`` (after
``licensing/0003`` and ``organization_knowledge/0033``), and it is deliberate: a
migration is a frozen artifact that must replay against the framework of its own
time, so it cannot import a helper whose behaviour a later change could alter. The
three copies are identical today; if one is ever corrected, the others stay as the
history they are.

RECOVERY AFTER A FAILED BUILD. A cancelled or crashed ``CREATE INDEX
CONCURRENTLY`` leaves an INVALID index with this name behind, and a re-run then
fails on the existing name. On PostgreSQL: ``DROP INDEX CONCURRENTLY IF EXISTS
taskout_name_created_idx`` and re-run the migration; the build is idempotent
otherwise, and nothing depends on the index existing for correctness.
"""

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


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
        ("task_outbox", "0010_dispatchersingleflightlease_cc_app_policy"),
    ]

    operations = [
        VendorSafeAddIndexConcurrently(
            model_name="taskoutbox",
            index=models.Index(
                fields=["organization", "task_name", "-created_at", "-id"],
                name="taskout_name_created_idx",
            ),
        ),
    ]
