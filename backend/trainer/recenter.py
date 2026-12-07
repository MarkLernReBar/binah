"""Start a re-centering session from an applied one.

Ported from ``backend/trainer/recenter.py``. Re-centering is not a re-run: the
new session's ``baseline`` weighting variant carries the weights the source
session applied, so the operator is comparing future candidates against where
the profile IS, not against an empty preset. The provenance is kept on the new
session's ``metadata`` (``recentered_from_session_id``, ``baseline_weights``),
which is what the operator-visibility read model uses to label a run as a
follow-up.
"""

from __future__ import annotations

from typing import Any

from django.db import transaction

from tenancy.connection_manager import current_tenant_db_alias

from .models import TrainerSession
from .services import build_weighting_variants, create_trainer_session


def create_recentering_session(
    *,
    source_session: TrainerSession,
    created_by=None,
) -> tuple[TrainerSession, dict[str, Any]]:
    """Create the follow-up session, or explain why it was refused.

    In-body atomic (source contract 12). ``create_trainer_session`` opens its own
    atomic from the same alias, so the inner block is a savepoint rather than a
    second top-level transaction (contract 13).
    """

    with transaction.atomic(using=current_tenant_db_alias()):
        if source_session.status != TrainerSession.Status.APPLIED:
            return source_session, {
                "created": False,
                "reason": "source_session_not_applied",
            }

        overrides = source_session.context_profile.source_overrides or {}
        baseline_weights = overrides.get("data_source_weights") or {}
        session = create_trainer_session(
            organization=source_session.organization,
            context_profile=source_session.context_profile,
            created_by=created_by,
            purpose=TrainerSession.Purpose.RECENTERING,
            weighting_variants=build_weighting_variants(baseline_weights=baseline_weights),
        )
        session.metadata = {
            "recentered_from_session_id": str(source_session.id),
            "baseline_weights": baseline_weights,
        }
        session.save(update_fields=["metadata", "updated_at"])

        return session, {
            "created": True,
            "session_id": str(session.id),
            "source_session_id": str(source_session.id),
            "purpose": session.purpose,
        }
