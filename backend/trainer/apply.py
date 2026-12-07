"""Turn decided comparisons into applied data-source weights, and review them.

Ported from ``backend/trainer/apply.py``. The rule set is unchanged:

* a win is attributed to the CHOSEN candidate's ``variant_key``;
* ``neither`` contributes nothing;
* the winning variant is the one with the most wins;
* its ``data_source_weights`` become the base, then active ``AIPreference`` rows
  nudge them (``PREFERENCE_WEIGHT_NUDGES``), then they are normalized to 100;
* the result is written to ``source_overrides["data_source_weights"]`` with a
  ``trainer_calibration`` provenance block and a ``pending_admin_review`` status;
* an audit event is appended and the session moves to APPLIED.

A HUMAN REVIEWS WHAT THE MACHINE APPLIED. ``record_applied_weights_review``
records accept/reject without touching the weights themselves: the operator's
decision is a separate fact from the calibration, so rejecting does not revert
anything and does not need to re-run the tally.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from django.db import transaction
from django.utils import timezone

from learning_support.models import AIPreference
from tenancy.connection_manager import current_tenant_db_alias

from .models import TrainerComparison, TrainerSession

PREFERENCE_WEIGHT_NUDGES: dict[str, dict[str, dict[str, int]]] = {
    "tone": {
        "formal": {"company_research": 5, "value_props": 5, "prospect_research": -3},
        "casual": {"prospect_research": 5, "linkedin_data": 5, "company_research": -3},
    },
    "length": {
        "concise": {"contact_info": 5, "prospect_research": -5},
        "detailed": {"company_research": 5, "case_studies": 5, "contact_info": -5},
    },
}


def _normalize_weights(weights: dict[str, int]) -> dict[str, int]:
    """Drop non-positive sources and scale the rest to sum to 100.

    The last item absorbs the rounding remainder so the published weights always
    sum to exactly 100 — a set that sums to 99 reads as a bug to every operator
    who adds it up.
    """

    positive = {key: max(0, int(value)) for key, value in weights.items() if int(value) > 0}
    if not positive:
        return {}
    total = sum(positive.values())
    if total == 100:
        return positive
    if total == 0:
        return positive
    scaled: dict[str, int] = {}
    running = 0
    items = list(positive.items())
    for index, (key, value) in enumerate(items):
        if index == len(items) - 1:
            scaled[key] = max(0, 100 - running)
        else:
            portion = max(1, round((value / total) * 100))
            scaled[key] = portion
            running += portion
    return scaled


def _variant_key_for_comparison(comparison: TrainerComparison) -> str | None:
    if comparison.choice == TrainerComparison.Choice.A:
        candidate = comparison.candidate_a or {}
    elif comparison.choice == TrainerComparison.Choice.B:
        candidate = comparison.candidate_b or {}
    else:
        return None
    variant_key = str(candidate.get("variant_key") or "").strip()
    return variant_key or None


def tally_variant_wins(session: TrainerSession) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for comparison in session.comparisons.exclude(choice__isnull=True).exclude(
        choice=TrainerComparison.Choice.NEITHER
    ):
        variant_key = _variant_key_for_comparison(comparison)
        if variant_key:
            counts[variant_key] += 1
    return dict(counts)


def _weights_for_variant_key(session: TrainerSession, variant_key: str) -> dict[str, int]:
    for variant in session.weighting_variants or []:
        if str(variant.get("variant_key") or "") == variant_key:
            raw = variant.get("data_source_weights") or {}
            return {str(key): int(value) for key, value in raw.items()}
    return {}


def _nudge_weights_from_preferences(
    *,
    organization,
    user,
    base_weights: dict[str, int],
) -> dict[str, int]:
    """Apply learned preferences to the base weights.

    Scope is the source's: active, non-rejected preferences for the organization,
    narrowed to this user plus org-wide rows when a user is supplied. A
    user-specific preference must not move another person's calibration, and an
    org-wide one must move everybody's.
    """

    weights = dict(base_weights)
    preferences = AIPreference.objects.filter(
        organization=organization,
        is_active=True,
        is_user_rejected=False,
    )
    if user is not None:
        preferences = preferences.filter(user__in=[user, None])

    for preference in preferences:
        category_nudges = PREFERENCE_WEIGHT_NUDGES.get(preference.category) or {}
        value_key = str((preference.preference_value or {}).get("style") or "").strip().lower()
        if not value_key:
            value_key = str(preference.preference_key or "").strip().lower()
        nudges = category_nudges.get(value_key) or {}
        for source_key, delta in nudges.items():
            weights[source_key] = weights.get(source_key, 0) + int(delta)

    return _normalize_weights(weights)


def _session_stamp(session: TrainerSession) -> dict[str, Any]:
    """What THIS session applied, as it recorded it at apply time.

    The profile carries only its LATEST calibration, so reading it back for an
    older session reported the newest variant and weights under the older
    session's id — two sessions' history collapsed into one answer. The stamp is
    written by :func:`apply_learned_preferences_to_context_profile` inside the
    same save as the apply itself, and is absent only on sessions applied before
    it existed (which fall back to the profile block, honestly, because that is
    all those rows ever had).
    """

    metadata = session.metadata if isinstance(session.metadata, dict) else {}
    stamp = metadata.get("applied_calibration")
    return dict(stamp) if isinstance(stamp, dict) else {}


def build_applied_weights_review(session: TrainerSession) -> dict[str, Any] | None:
    """The operator readback of what this session put on the profile, or None."""

    if session.status != TrainerSession.Status.APPLIED:
        return None

    context_profile = session.context_profile
    overrides = dict(context_profile.source_overrides or {})
    calibration = dict(overrides.get("trainer_calibration") or {})
    stamp = _session_stamp(session)
    weights = dict(stamp.get("data_source_weights") or overrides.get("data_source_weights") or {})
    winning_variant = stamp.get("winning_variant_key", calibration.get("winning_variant_key"))

    return {
        "session_id": str(session.id),
        "context_profile_id": str(context_profile.id),
        "context_profile_name": context_profile.name,
        "context_profile_slug": context_profile.slug,
        "winning_variant_key": winning_variant,
        "variant_win_counts": stamp.get("variant_win_counts")
        or calibration.get("variant_win_counts")
        or {},
        "data_source_weights": weights,
        "applied_at": stamp.get("applied_at")
        or calibration.get("applied_at")
        or (session.applied_at.isoformat() if session.applied_at else None),
        "applied_by_id": stamp.get("applied_by_id", calibration.get("applied_by_id")),
        "review_status": overrides.get("trainer_review_status") or "pending_admin_review",
    }


def record_applied_weights_review(
    *,
    session: TrainerSession,
    reviewer,
    decision: str,
    note: str = "",
) -> dict[str, Any]:
    """Record an accept/reject of the applied weights.

    In-body atomic, not a decorator: a decorator argument is evaluated at import
    time and cannot carry a per-request tenant alias (source contract 12).
    """

    with transaction.atomic(using=current_tenant_db_alias()):
        review = build_applied_weights_review(session)
        if review is None:
            return {"recorded": False, "reason": "session_not_applied"}

        normalized = str(decision or "").strip().lower()
        if normalized not in {"accepted", "rejected"}:
            return {"recorded": False, "reason": "invalid_decision"}

        context_profile = session.context_profile
        overrides = dict(context_profile.source_overrides or {})
        calibration = dict(overrides.get("trainer_calibration") or {})
        calibration["review_decision"] = normalized
        calibration["review_note"] = str(note or "").strip()
        calibration["reviewed_at"] = timezone.now().isoformat()
        calibration["reviewed_by_id"] = getattr(reviewer, "id", None)
        overrides["trainer_calibration"] = calibration
        overrides["trainer_review_status"] = (
            "accepted_by_admin" if normalized == "accepted" else "rejected_by_admin"
        )
        context_profile.source_overrides = overrides
        context_profile.updated_by = reviewer
        context_profile.save(update_fields=["source_overrides", "updated_by", "updated_at"])

        # The decision belongs to THIS session as well as to the profile: the
        # profile only ever holds the latest one, so a history read of an earlier
        # session would otherwise report a later decision as its own.
        stamp = _session_stamp(session)
        stamp["review_decision"] = normalized
        stamp["review_note"] = str(note or "").strip()
        stamp["reviewed_at"] = calibration["reviewed_at"]
        stamp["reviewed_by_id"] = calibration["reviewed_by_id"]
        metadata = dict(session.metadata or {})
        metadata["applied_calibration"] = stamp
        session.metadata = metadata
        session.save(update_fields=["metadata", "updated_at"])

        return {
            "recorded": True,
            "decision": normalized,
            "review_status": overrides["trainer_review_status"],
            "applied_weights_review": build_applied_weights_review(session),
        }


def session_ready_to_apply(session: TrainerSession) -> tuple[bool, str]:
    """Three distinct refusals, because each needs a different operator action."""

    if session.status == TrainerSession.Status.APPLIED:
        return False, "already_applied"
    pending = session.comparisons.filter(choice__isnull=True).count()
    if pending:
        return False, "comparisons_pending"
    completed = (
        session.comparisons.exclude(choice__isnull=True)
        .exclude(choice=TrainerComparison.Choice.NEITHER)
        .count()
    )
    if completed == 0:
        return False, "no_completed_choices"
    return True, ""


def apply_learned_preferences_to_context_profile(
    *,
    session: TrainerSession,
    applied_by=None,
) -> dict[str, Any]:
    """Apply the session's outcome to its target profile.

    In-body atomic, not a decorator (source contract 12).
    """

    with transaction.atomic(using=current_tenant_db_alias()):
        ready, reason = session_ready_to_apply(session)
        if not ready:
            return {"applied": False, "reason": reason}

        variant_wins = tally_variant_wins(session)
        if not variant_wins:
            return {"applied": False, "reason": "no_variant_keys_in_choices"}

        winning_variant = max(variant_wins, key=variant_wins.get)
        base_weights = _weights_for_variant_key(session, winning_variant)
        if not base_weights:
            return {"applied": False, "reason": "winning_variant_has_no_weights"}

        nudged_weights = _nudge_weights_from_preferences(
            organization=session.organization,
            user=applied_by,
            base_weights=base_weights,
        )

        context_profile = session.context_profile
        overrides = dict(context_profile.source_overrides or {})
        overrides["data_source_weights"] = nudged_weights
        overrides["trainer_review_status"] = "pending_admin_review"
        overrides["trainer_calibration"] = {
            "session_id": str(session.id),
            "winning_variant_key": winning_variant,
            "variant_win_counts": variant_wins,
            "applied_at": timezone.now().isoformat(),
            "applied_by_id": getattr(applied_by, "id", None),
        }
        context_profile.source_overrides = overrides
        context_profile.updated_by = applied_by
        context_profile.save(update_fields=["source_overrides", "updated_by", "updated_at"])

        # Imported here, not at module scope: ``trainer.audit`` imports
        # ``trainer.models``, and keeping the edge local mirrors the source and
        # keeps this module importable from a migration-time context.
        from .audit import append_trainer_audit_event

        append_trainer_audit_event(
            context_profile=context_profile,
            event_type="preferences_applied",
            payload={
                "session_id": str(session.id),
                "winning_variant_key": winning_variant,
                "data_source_weights": nudged_weights,
                "variant_win_counts": variant_wins,
            },
        )

        applied_at = timezone.now()
        session.status = TrainerSession.Status.APPLIED
        session.applied_at = applied_at
        # The session's OWN record of what it applied. The profile keeps the
        # latest calibration only, so without this an organization with two
        # applied sessions could not tell them apart afterwards. Written in the
        # same save as the status, so there is no window where an APPLIED session
        # claims no calibration.
        metadata = dict(session.metadata or {})
        metadata["applied_calibration"] = {
            "session_id": str(session.id),
            "winning_variant_key": winning_variant,
            "variant_win_counts": variant_wins,
            "data_source_weights": nudged_weights,
            "applied_at": applied_at.isoformat(),
            "applied_by_id": getattr(applied_by, "id", None),
        }
        session.metadata = metadata
        session.save(update_fields=["status", "applied_at", "updated_at", "metadata"])

        return {
            "applied": True,
            "context_profile_id": str(context_profile.id),
            "winning_variant_key": winning_variant,
            "variant_win_counts": variant_wins,
            "data_source_weights": nudged_weights,
        }
