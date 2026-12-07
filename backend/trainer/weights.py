"""Resolve trainer-calibrated data-source weights from the calibrated profile.

Ported from ``backend/trainer/weights.py``.

This is the READ side of the loop and the reason the trainer is worth running:
generation asks "what should I weight?", and once a session has been applied the
answer comes from the calibration instead of the default preset.
``allow_ai_adjustment`` is False on purpose — a profile an operator calibrated
must not be silently re-tuned by the model it is calibrating.

CALLERS OUTSIDE THIS SLICE: the source's ``ai_agents.context_service`` folds this
into the assembled generation context and renders a "## Data Source Weights"
section from it. ``ai_agents`` is a separate extraction root; this module is the
whole contract it needs (see the report's integration contract).
"""

from __future__ import annotations

from typing import Any, Mapping

from context_profiles.models import ContextProfile


def _format_trainer_weight_config(
    *,
    weights: Mapping[str, Any],
    context_profile: ContextProfile,
    calibration: Mapping[str, Any],
) -> dict[str, Any]:
    normalized = {str(key): int(value) for key, value in weights.items() if int(value) > 0}
    priority_order = [
        key for key, value in sorted(normalized.items(), key=lambda item: item[1], reverse=True)
    ]
    return {
        "weights": normalized,
        "weight_mode": "trainer_calibration",
        "allow_ai_adjustment": False,
        "last_optimized_at": calibration.get("applied_at"),
        "priority_order": priority_order,
        "top_priority": priority_order[0] if priority_order else None,
        "source": "context_profile_trainer_calibration",
        "context_profile_id": str(context_profile.id),
        "context_profile_slug": context_profile.slug,
        "trainer_session_id": calibration.get("session_id"),
        "trainer_review_status": (context_profile.source_overrides or {}).get(
            "trainer_review_status"
        ),
    }


def resolve_trainer_data_source_weights(
    organization,
    *,
    context_profile_id: str | None = None,
) -> dict[str, Any] | None:
    """Trainer-applied weights for the named (or default) profile, or None.

    ``None`` means "this organization has no calibration" — the caller must fall
    back to its own defaults, not to empty weights. A profile whose overrides
    carry weights but NO ``trainer_calibration.session_id`` also answers None: a
    hand-written ``data_source_weights`` blob is not a calibration, and labelling
    it as one would claim a training run that never happened.
    """

    queryset = ContextProfile.objects.filter(organization=organization, is_active=True)
    profile: ContextProfile | None
    if context_profile_id:
        profile = queryset.filter(id=context_profile_id).first()
    else:
        profile = queryset.filter(is_default=True).first() or queryset.order_by("name").first()

    if profile is None:
        return None

    overrides = dict(profile.source_overrides or {})
    raw_weights = overrides.get("data_source_weights") or {}
    if not isinstance(raw_weights, dict) or not raw_weights:
        return None

    calibration = dict(overrides.get("trainer_calibration") or {})
    if not calibration.get("session_id"):
        return None

    return _format_trainer_weight_config(
        weights=raw_weights,
        context_profile=profile,
        calibration=calibration,
    )
