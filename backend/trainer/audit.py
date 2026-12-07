"""Operator-visible trainer calibration audit trail.

Ported from ``backend/trainer/audit.py``.

WHERE THE LOG LIVES, AND WHY IT IS CAPPED
-----------------------------------------
The log is an append-only LIST inside ``metadata["trainer_audit_log"]`` on the
calibrated profile, not its own table. That is the source's shape and it is kept
because the write is part of the same row update as the weights it describes: one
statement, no partial apply, and a reader that already has the profile needs no
join.

The cap (last 50) is also the source's, and it is a real limitation rather than a
detail: entry 51 evicts entry 1. :func:`build_calibration_history` therefore
reports what the log still holds, not what ever happened — and the APPLIED
session rows are the durable record that survives eviction.
"""

from __future__ import annotations

from typing import Any

from django.utils import timezone

from context_profiles.models import ContextProfile

from .models import TrainerSession

#: How many audit entries one profile keeps. Source value; eviction is FIFO.
AUDIT_LOG_CAP = 50


def append_trainer_audit_event(
    *,
    context_profile: ContextProfile,
    event_type: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    metadata = dict(context_profile.metadata or {})
    history = list(metadata.get("trainer_audit_log") or [])
    entry = {
        "event_type": event_type,
        "recorded_at": timezone.now().isoformat(),
        **payload,
    }
    history.append(entry)
    metadata["trainer_audit_log"] = history[-AUDIT_LOG_CAP:]
    context_profile.metadata = metadata
    context_profile.save(update_fields=["metadata", "updated_at"])
    return entry


def build_calibration_history(*, organization, limit: int = 25) -> dict[str, Any]:
    """Applied sessions plus the surviving audit events, both newest first."""

    bounded = max(1, min(int(limit), 100))
    sessions = (
        TrainerSession.objects.filter(
            organization=organization,
            status=TrainerSession.Status.APPLIED,
        )
        .select_related("context_profile")
        .order_by("-applied_at")[:bounded]
    )

    rows: list[dict[str, Any]] = []
    for session in sessions:
        profile = session.context_profile
        overrides = dict(profile.source_overrides or {})
        calibration = dict(overrides.get("trainer_calibration") or {})
        # The session's own stamp first: the profile holds only its latest
        # calibration, and reporting that under an older session's id would be a
        # history that merges two runs into one answer. Sessions applied before
        # the stamp existed fall back to the profile block, which is all those
        # rows ever recorded.
        stamp = (session.metadata or {}).get("applied_calibration")
        stamp = dict(stamp) if isinstance(stamp, dict) else {}
        rows.append(
            {
                "session_id": str(session.id),
                "purpose": session.purpose,
                "applied_at": session.applied_at.isoformat() if session.applied_at else None,
                "context_profile_id": str(profile.id),
                "context_profile_name": profile.name,
                "data_source_weights": stamp.get("data_source_weights")
                or overrides.get("data_source_weights")
                or {},
                "review_status": overrides.get("trainer_review_status"),
                "winning_variant_key": stamp.get(
                    "winning_variant_key", calibration.get("winning_variant_key")
                ),
                "review_decision": stamp.get(
                    "review_decision", calibration.get("review_decision")
                ),
            }
        )

    profiles = ContextProfile.objects.filter(organization=organization).only(
        "id", "name", "metadata"
    )
    audit_events: list[dict[str, Any]] = []
    for profile in profiles:
        for event in (profile.metadata or {}).get("trainer_audit_log") or []:
            if not isinstance(event, dict):
                continue
            audit_events.append(
                {
                    "context_profile_id": str(profile.id),
                    "context_profile_name": profile.name,
                    **event,
                }
            )
    audit_events.sort(key=lambda item: str(item.get("recorded_at") or ""), reverse=True)

    return {
        "applied_sessions": rows,
        "audit_events": audit_events[:bounded],
    }
