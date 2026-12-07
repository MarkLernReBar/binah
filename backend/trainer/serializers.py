"""Typed serializers for trainer operator-visibility endpoints.

Ported from ``backend/trainer/serializers.py``. These pin the response shape of
the read-only operator API so a frontend can build stable adapters instead of
consuming raw audit-log JSON.

They are plain ``Serializer`` declarations over dicts the read models already
produced — not ``ModelSerializer``. The read models derive fields (``trigger``,
``summary``, ``weight_deltas``) that do not exist as columns, and validating
derived output against a model would be checking the wrong thing.

Every other trainer response is a hand-built dict, exactly as upstream: those
payloads are written by one view from one model read, and a serializer layer over
them would be a second definition of the same shape with no reader.

THE THREE INPUT CONTRACTS BELOW ARE NEW, AND THEY ARE STRICT ON PURPOSE.
A trainer session used to be creatable only from Python, so the shape was
whatever the caller passed. Over HTTP the shape is a contract, and the one thing
the client may never contribute is a VERDICT: no score, no prescreen status, no
choice, no approval. :func:`find_client_verdict_fields` names those fields
explicitly and the views refuse a request containing one, rather than silently
dropping it — a client that believes it set a score must be told that it did
not.
"""

from __future__ import annotations

from typing import Any, Iterable

from rest_framework import serializers

from .models import TrainerSession
from .operator_visibility import TRIGGER_MANUAL, TRIGGER_SCHEDULED

#: Fields a client may never supply. Each one is a server-side decision:
#: ``overall_score``/``scores`` are the judge's, ``judge_prescreen`` and
#: ``prescreen_status`` are the rubric's, ``choice``/``completed_at`` are the
#: member's, and the approval fields are the administrator's.
CLIENT_VERDICT_FIELDS: tuple[str, ...] = (
    "overall_score",
    "scores",
    "score",
    "judge_prescreen",
    "judge_score",
    "prescreen_status",
    "choice",
    "completed_at",
    "operator_approved_at",
    "operator_approved_by",
    "applied_at",
    "applied_by",
)

#: Fields that carry scores at any depth of a comparison row, so a nested
#: ``judge_prescreen`` cannot smuggle one past the top-level check.
CLIENT_VERDICT_PATHS: tuple[str, ...] = ("judge", "verdict", "prescreen")


def find_client_verdict_fields(payload: Any) -> list[str]:
    """Every verdict-shaped key in the request, as dotted paths.

    Recursive, bounded by what a JSON body can hold. Naming the offending path
    is what makes the refusal actionable instead of a generic 400.
    """

    found: list[str] = []

    def walk(value: Any, prefix: str, depth: int) -> None:
        if depth > 6:
            return
        if isinstance(value, dict):
            for raw_key, child in value.items():
                key = str(raw_key)
                path = f"{prefix}.{key}" if prefix else key
                if key in CLIENT_VERDICT_FIELDS:
                    found.append(path)
                walk(child, path, depth + 1)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                walk(child, f"{prefix}[{index}]" if prefix else f"[{index}]", depth + 1)

    walk(payload, "", 0)
    return found


class WeightingVariantSerializer(serializers.Serializer):
    """One weighting variant a session puts on the table."""

    variant_key = serializers.CharField(max_length=64)
    label = serializers.CharField(max_length=160, required=False, allow_blank=True, default="")
    data_source_weights = serializers.DictField(
        child=serializers.IntegerField(min_value=0, max_value=100),
        required=False,
        default=dict,
    )


class TrainerSessionCreateSerializer(serializers.Serializer):
    """A new calibration session against one context profile.

    ``context_profile_id`` is resolved by the view against the request's
    organization, so a profile id from another tenant is a 404 and never an
    operand.
    """

    context_profile_id = serializers.UUIDField()
    purpose = serializers.ChoiceField(
        choices=TrainerSession.Purpose.choices,
        required=False,
        default=TrainerSession.Purpose.INITIAL_CALIBRATION,
    )
    target_comparisons_per_user = serializers.IntegerField(
        required=False, min_value=1, max_value=200, default=20
    )
    prescreen_floor_score = serializers.IntegerField(
        required=False, min_value=0, max_value=100, default=60
    )
    weighting_variants = WeightingVariantSerializer(many=True, required=False)

    def validate_weighting_variants(self, value: Iterable[dict]) -> list[dict]:
        variants = list(value)
        if not variants:
            return variants
        keys = [str(variant.get("variant_key") or "").strip() for variant in variants]
        if any(not key for key in keys):
            raise serializers.ValidationError("each variant needs a variant_key")
        if len(set(keys)) != len(keys):
            raise serializers.ValidationError("variant_key values must be unique")
        for variant in variants:
            variant["variant_key"] = str(variant["variant_key"]).strip()
            variant["label"] = str(variant.get("label") or variant["variant_key"]).strip()
            variant["data_source_weights"] = {
                str(key): int(weight)
                for key, weight in (variant.get("data_source_weights") or {}).items()
            }
        return variants


class TrainerComparisonRowSerializer(serializers.Serializer):
    """One authentic pair, as the administrator typed or pasted it.

    Both sides are named explicitly (``subject_a``/``body_a``), and a
    ``variant_key`` per side is what makes the tally able to attribute a win.
    """

    assigned_to = serializers.EmailField(required=False, allow_blank=True, default="")
    contact_ref = serializers.JSONField(required=False, default=dict)
    subject_a = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    body_a = serializers.CharField(required=False, allow_blank=True, default="")
    subject_b = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    body_b = serializers.CharField(required=False, allow_blank=True, default="")
    variant_key_a = serializers.CharField(max_length=64, required=False, allow_blank=True, default="")
    variant_key_b = serializers.CharField(max_length=64, required=False, allow_blank=True, default="")
    presentation_order_swapped = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs: dict) -> dict:
        for side in ("a", "b"):
            if not str(attrs.get(f"subject_{side}") or "").strip() and not str(
                attrs.get(f"body_{side}") or ""
            ).strip():
                raise serializers.ValidationError(
                    f"candidate_{side} needs a subject or a body"
                )
        contact_ref = attrs.get("contact_ref") or {}
        if not isinstance(contact_ref, dict):
            raise serializers.ValidationError("contact_ref must be an object")
        return attrs


class TrainerComparisonImportSerializer(serializers.Serializer):
    """A batch of pairs for one session."""

    comparisons = TrainerComparisonRowSerializer(many=True, allow_empty=False)

    def validate_comparisons(self, value: list[dict]) -> list[dict]:
        if len(value) > 200:
            raise serializers.ValidationError("at most 200 comparisons per request")
        return value


class RecenterRunSerializer(serializers.Serializer):
    session_id = serializers.CharField()
    context_profile_id = serializers.CharField()
    context_profile_name = serializers.CharField()
    trigger = serializers.ChoiceField(choices=[TRIGGER_SCHEDULED, TRIGGER_MANUAL])
    status = serializers.ChoiceField(choices=TrainerSession.Status.choices)
    review_status = serializers.CharField(allow_null=True)
    source_session_id = serializers.CharField(allow_null=True)
    created_at = serializers.CharField()
    applied_at = serializers.CharField(allow_null=True)


class TrainerAuditEventDetailsSerializer(serializers.Serializer):
    winning_variant_key = serializers.CharField(allow_null=True)
    data_source_weights = serializers.DictField(child=serializers.IntegerField())
    weight_deltas = serializers.DictField(child=serializers.IntegerField())
    source_session_id = serializers.CharField(allow_null=True)
    recenter_session_id = serializers.CharField(allow_null=True)
    interval_days = serializers.IntegerField(allow_null=True)


class TrainerAuditEventSerializer(serializers.Serializer):
    context_profile_id = serializers.CharField()
    context_profile_name = serializers.CharField()
    event_type = serializers.CharField()
    session_id = serializers.CharField(allow_null=True)
    recorded_at = serializers.CharField()
    review_status = serializers.CharField(allow_null=True)
    summary = serializers.CharField()
    details = TrainerAuditEventDetailsSerializer()
