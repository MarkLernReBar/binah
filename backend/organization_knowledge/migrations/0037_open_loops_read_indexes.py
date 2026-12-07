"""Build open-loops and eligible-projection read indexes without blocking writes.

Five additive indexes, each justified by statements ``open_loops_page`` runs on
staging against a ~100k-candidate / ~99k-projection organization where >98% of
accepted revisions are non-knowledge outcome/effect records:

* ``ok_rev_knowledge_claim_idx`` -- partial covering index over knowledge
  revisions excluding ``NON_KNOWLEDGE_CLAIM_TYPES``. Drives
  ``_eligible_projections``, ``_clean_up_items``, and ``_fresh_look_items``
  from ~1.4k knowledge rows instead of scanning ~100k outcome rows.
* ``ok_rev_org_candidate_idx`` -- composite ``(organization, candidate)`` index
  for the ``~Exists(accepted)`` anti-join in ``_pending_candidate_queryset``
  (previously a 420 MB seq scan on staging).
* ``ok_proj_restricted_scope_idx`` -- partial covering index over projections
  with non-empty ``required_access_grants``. Turns
  ``_restricted_entity_subject_keys``, ``_has_hidden_projections``, and the
  unauthorized-projection check in ``_pending_candidate_queryset`` from full
  projection scans into sub-millisecond probes.
* ``ok_proj_org_subject_grants_idx`` -- ``(organization, object_type,
  subject_ref)`` covering ``required_access_grants`` for
  ``_pending_candidate_queryset`` grant checks (previously scanning all 99k
  projections because ``publisher_key`` leads the unique index).
* ``ok_cand_org_created_idx`` -- ``(organization, created_at, id)`` covering
  ``(compiler_key, source_revision)`` so ``_pending_candidate_queryset`` /
  ``_queue_items`` walks candidates in order without touching wide JSONB heap
  rows for already-accepted candidates.

Uses ``CREATE INDEX CONCURRENTLY`` in an ``atomic = False`` migration with
``VendorSafeAddIndexConcurrently`` (same pattern as
``0033_workspace_read_indexes``) so PostgreSQL writes are never blocked and
SQLite migration graph replay keeps working.
"""

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models
from django.db.models import Q

_NON_KNOWLEDGE_CLAIM_TYPES = (
    "action_informed_by_claim",
    "governed_action_outcome",
    "integration_terminal_outcome",
    "research_stage_outcome",
)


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
        ("organization_knowledge", "0036_brain_page_edit_source_state"),
    ]

    operations = [
        VendorSafeAddIndexConcurrently(
            model_name="knowledgecandidate",
            index=models.Index(
                fields=["organization", "created_at", "id"],
                include=["compiler_key", "source_revision"],
                name="ok_cand_org_created_idx",
            ),
        ),
        VendorSafeAddIndexConcurrently(
            model_name="acceptedknowledgeprojection",
            index=models.Index(
                fields=["organization", "object_type", "subject_ref"],
                include=[
                    "id",
                    "status",
                    "current_revision_id",
                    "required_access_grants",
                ],
                name="ok_proj_restricted_scope_idx",
                condition=~Q(required_access_grants=[]),
            ),
        ),
        VendorSafeAddIndexConcurrently(
            model_name="acceptedknowledgeprojection",
            index=models.Index(
                fields=["organization", "object_type", "subject_ref"],
                include=["required_access_grants"],
                name="ok_proj_org_subject_grants_idx",
            ),
        ),
        VendorSafeAddIndexConcurrently(
            model_name="acceptedknowledgerevision",
            index=models.Index(
                fields=["organization", "projection", "id"],
                include=["claim_type", "as_of"],
                name="ok_rev_knowledge_claim_idx",
                condition=~Q(claim_type__in=_NON_KNOWLEDGE_CLAIM_TYPES),
            ),
        ),
        VendorSafeAddIndexConcurrently(
            model_name="acceptedknowledgerevision",
            index=models.Index(
                fields=["organization", "candidate"],
                name="ok_rev_org_candidate_idx",
            ),
        ),
    ]
