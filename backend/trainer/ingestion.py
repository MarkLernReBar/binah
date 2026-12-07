"""Feed a decided comparison back into the preference-learning loop.

Ported from ``backend/trainer/ingestion.py``. One decision becomes ONE
``ContentEdit``: the chosen candidate's body is the "original", the operator's
edit (when they wrote one) is the "edited" body. The learner then infers
preferences from the delta.

IDEMPOTENT BY PROVENANCE, NOT BY A FLAG. Before writing, this looks for a
``ContentEdit`` whose ``ai_inferred_preference["trainer_comparison_id"]`` is this
comparison. A pick can be re-sent; a second row would train the same preference
twice and double its sample count.

A connector may supply a sequence ID. In a standalone workspace the member’s
comparison and session identify the edit; the learned preference is user-scoped.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.db import transaction

from learning_support.models import ContentEdit
from learning_support.preferences import PreferenceLearningService
from learning_support.sequences import resolve_calibration_sequence_id
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import tenant_database_unit_if_unbound

from .models import TrainerComparison


def _chosen_candidate_body(comparison: TrainerComparison) -> str:
    if comparison.choice == TrainerComparison.Choice.A:
        candidate = comparison.candidate_a
    elif comparison.choice == TrainerComparison.Choice.B:
        candidate = comparison.candidate_b
    else:
        return ""
    return str((candidate or {}).get("body") or "").strip()


def ingest_trainer_comparison_edit(*, comparison: TrainerComparison) -> dict[str, Any]:
    """Create (or recognize) the ContentEdit for a decided comparison."""

    using = current_tenant_db_alias()
    with tenant_database_unit_if_unbound(comparison.organization_id, using=using), transaction.atomic(using=using):
        comparison = TrainerComparison.objects.select_for_update().get(
            pk=comparison.pk, organization_id=comparison.organization_id
        )
        if comparison.choice in (None, TrainerComparison.Choice.NEITHER):
            return {"ingested": False, "reason": "no_winning_choice"}

        original_body = _chosen_candidate_body(comparison)
        if not original_body and not comparison.edit_text.strip():
            return {"ingested": False, "reason": "empty_candidate_bodies"}

        edited_body = comparison.edit_text.strip() or original_body
        if not edited_body:
            return {"ingested": False, "reason": "empty_edited_body"}

        sequence_id = resolve_calibration_sequence_id(organization=comparison.organization)

        existing = ContentEdit.objects.filter(
            organization=comparison.organization,
            ai_inferred_preference__trainer_comparison_id=str(comparison.id),
        ).first()
        if existing is not None:
            return {
                "ingested": False,
                "reason": "already_ingested",
                "content_edit_id": str(existing.id),
            }

        word_delta = len(edited_body.split()) - len(original_body.split())
        char_delta = len(edited_body) - len(original_body)
        edit_type = "tone_adjustment" if comparison.edit_text.strip() else "minor_tweak"

        content_edit = ContentEdit.objects.create(
            organization=comparison.organization,
            sequence_id=sequence_id,
            edited_by=comparison.assigned_to,
            original_subject="",
            original_body=original_body or edited_body,
            edited_subject="",
            edited_body=edited_body,
            edit_type=edit_type,
            edit_magnitude=Decimal("0.5") if comparison.edit_text.strip() else Decimal("0.2"),
            word_count_delta=word_delta,
            character_count_delta=char_delta,
            ai_inferred_preference={
                "source": "trainer_pairwise",
                "trainer_comparison_id": str(comparison.id),
                "trainer_session_id": str(comparison.session_id),
                "choice": comparison.choice,
            },
            is_processed=False,
        )

        learning_stats = PreferenceLearningService(
            organization=comparison.organization
        ).process_edit(content_edit)

        return {
            "ingested": True,
            "content_edit_id": str(content_edit.id),
            "learning_stats": learning_stats,
        }
