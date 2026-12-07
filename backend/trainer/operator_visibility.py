"""Org-scoped operator visibility over trainer recenter runs and the apply audit trail.

Ported from ``backend/trainer/operator_visibility.py``.

Read models only: everything here is derived from ``TrainerSession`` rows and the
append-only ``trainer_audit_log`` that ``trainer.audit.append_trainer_audit_event``
stores on the calibrated profile's ``metadata``. Nothing here writes.

``weight_deltas`` is the interesting part. The audit log is append-only and
oldest-first, so a ``preferences_applied`` event is compared with the PREVIOUS
apply event on the SAME profile — not with the profile's current weights, and not
with another profile's. That is what makes "Company research 50% (-30)" mean "this
apply moved it 30 points down from where the last apply left it".
"""

from __future__ import annotations

from typing import Any

from context_profiles.models import ContextProfile

from .models import TrainerSession

DEFAULT_LIMIT = 25
MAX_LIMIT = 100

PREFERENCES_APPLIED_EVENT = "preferences_applied"
SCHEDULED_RECENTER_EVENT = "scheduled_recenter_created"

TRIGGER_SCHEDULED = "scheduled"
TRIGGER_MANUAL = "manual"


def clamp_limit(raw_limit: int | None) -> int:
    if raw_limit is None:
        return DEFAULT_LIMIT
    return max(1, min(int(raw_limit), MAX_LIMIT))


def _humanize_key(key: str) -> str:
    label = str(key or "").replace("_", " ").title()
    return label.replace("Linkedin", "LinkedIn")


def _str_or_none(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _int_weights(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    weights: dict[str, int] = {}
    for key, value in raw.items():
        try:
            weights[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return weights


def _weight_deltas(previous: dict[str, int], current: dict[str, int]) -> dict[str, int]:
    """Signed change per source, including sources that appeared or disappeared."""

    deltas: dict[str, int] = {}
    for key in sorted(set(previous) | set(current)):
        delta = current.get(key, 0) - previous.get(key, 0)
        if delta:
            deltas[key] = delta
    return deltas


def _org_profiles(organization):
    return ContextProfile.objects.filter(organization=organization).only(
        "id", "name", "metadata", "source_overrides"
    )


def _scheduled_recenter_session_ids(profiles) -> set[str]:
    session_ids: set[str] = set()
    for profile in profiles:
        for event in (profile.metadata or {}).get("trainer_audit_log") or []:
            if not isinstance(event, dict):
                continue
            if event.get("event_type") != SCHEDULED_RECENTER_EVENT:
                continue
            recenter_session_id = _str_or_none(event.get("recenter_session_id"))
            if recenter_session_id:
                session_ids.add(recenter_session_id)
    return session_ids


def build_recenter_runs(*, organization, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    """Scheduled + manual recentering activity for the organization, newest first.

    ``trigger`` is derived, not stored: a session is a SCHEDULED run when its id
    appears in a ``scheduled_recenter_created`` audit event, or when it has no
    ``created_by`` at all (a beat-created session has no actor). Anything else
    was started by a person.
    """

    bounded = clamp_limit(limit)
    profiles = list(_org_profiles(organization))
    scheduled_session_ids = _scheduled_recenter_session_ids(profiles)

    sessions = (
        TrainerSession.objects.filter(
            organization=organization,
            purpose=TrainerSession.Purpose.RECENTERING,
        )
        .select_related("context_profile")
        .order_by("-created_at")[:bounded]
    )

    runs: list[dict[str, Any]] = []
    for session in sessions:
        profile = session.context_profile
        overrides = dict(profile.source_overrides or {})
        session_metadata = dict(session.metadata or {})
        if str(session.id) in scheduled_session_ids or session.created_by_id is None:
            trigger = TRIGGER_SCHEDULED
        else:
            trigger = TRIGGER_MANUAL
        runs.append(
            {
                "session_id": str(session.id),
                "context_profile_id": str(profile.id),
                "context_profile_name": profile.name,
                "trigger": trigger,
                "status": session.status,
                "review_status": _str_or_none(overrides.get("trainer_review_status")),
                "source_session_id": _str_or_none(
                    session_metadata.get("recentered_from_session_id")
                ),
                "created_at": session.created_at.isoformat(),
                "applied_at": session.applied_at.isoformat() if session.applied_at else None,
            }
        )
    return runs


def _event_session_id(event: dict[str, Any]) -> str | None:
    if event.get("event_type") == SCHEDULED_RECENTER_EVENT:
        return _str_or_none(event.get("recenter_session_id"))
    return _str_or_none(event.get("session_id"))


def _summarize_event(
    *,
    event_type: str,
    event: dict[str, Any],
    weights: dict[str, int],
    deltas: dict[str, int],
) -> str:
    """The one human sentence an operator reads instead of raw JSON."""

    if event_type == PREFERENCES_APPLIED_EVENT:
        summary = "Trainer preferences applied"
        variant = _str_or_none(event.get("winning_variant_key"))
        if variant:
            summary += f' — winning variant "{_humanize_key(variant)}"'
        fragments: list[str] = []
        for source, value in sorted(weights.items(), key=lambda item: item[1], reverse=True):
            fragment = f"{_humanize_key(source)} {value}%"
            delta = deltas.get(source)
            if delta:
                fragment += f" ({delta:+d})"
            fragments.append(fragment)
        if fragments:
            summary += f"; weights: {', '.join(fragments)}"
        return summary
    if event_type == SCHEDULED_RECENTER_EVENT:
        summary = "Scheduled re-centering session created"
        interval_days = _int_or_none(event.get("interval_days"))
        if interval_days is not None:
            summary += f" (every {interval_days} days)"
        return summary
    return f"{_humanize_key(event_type)} recorded"


def build_preference_apply_audit_trail(
    *, organization, limit: int = DEFAULT_LIMIT
) -> list[dict[str, Any]]:
    """Org-wide trainer audit events across profiles, newest first.

    ``review_status`` is the profile's CURRENT status, applied to every event on
    that profile — the events themselves do not each carry a status. That is the
    source's behavior and it is stated here because it makes the field mean "the
    standing decision for this profile", not "the decision at that moment".
    """

    bounded = clamp_limit(limit)
    events: list[dict[str, Any]] = []
    for profile in _org_profiles(organization):
        review_status = _str_or_none(
            (dict(profile.source_overrides or {})).get("trainer_review_status")
        )
        previous_weights: dict[str, int] | None = None
        for event in (profile.metadata or {}).get("trainer_audit_log") or []:
            if not isinstance(event, dict):
                continue
            event_type = str(event.get("event_type") or "unknown")
            weights = _int_weights(event.get("data_source_weights"))
            deltas: dict[str, int] = {}
            if event_type == PREFERENCES_APPLIED_EVENT:
                if previous_weights is not None:
                    deltas = _weight_deltas(previous_weights, weights)
                previous_weights = weights
            interval_days = _int_or_none(event.get("interval_days"))
            events.append(
                {
                    "context_profile_id": str(profile.id),
                    "context_profile_name": profile.name,
                    "event_type": event_type,
                    "session_id": _event_session_id(event),
                    "recorded_at": str(event.get("recorded_at") or ""),
                    "review_status": review_status,
                    "summary": _summarize_event(
                        event_type=event_type,
                        event=event,
                        weights=weights,
                        deltas=deltas,
                    ),
                    "details": {
                        "winning_variant_key": _str_or_none(event.get("winning_variant_key")),
                        "data_source_weights": weights,
                        "weight_deltas": deltas,
                        "source_session_id": _str_or_none(event.get("source_session_id")),
                        "recenter_session_id": _str_or_none(event.get("recenter_session_id")),
                        "interval_days": interval_days,
                    },
                }
            )
    events.sort(key=lambda item: item["recorded_at"], reverse=True)
    return events[:bounded]
