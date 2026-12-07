"""Explicit plan/apply of an untouched baseline successor.

This command-only service cannot establish the deployment reader floor. Root/Ops
must verify that external precondition before authorizing apply. No generic
writer can select this exception; it never mutates old policy or saved pins.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from users.models import Organization
from .launch_contracts import ContextProfileWriteAdmissionError, collaborative_authoring_enabled
from .models import ContextProfile
from .provisioning import (
    AUTHORING_PROFILE_SLUG,
    DefaultContextProfileConflict,
    authoring_provisioned_field_values,
    context_profile_write_unit,
    provisioned_field_values,
)

MATCHER_VERSION: Literal["context-profile-baseline-matcher.v1"] = "context-profile-baseline-matcher.v1"
LEGACY_MATCHER_VERSION: Literal["context-profile-baseline-matcher.v2"] = "context-profile-baseline-matcher.v2"
LEGACY_POPULATION: Literal["legacy-v1-metadata-expanded-rev3.v1"] = "legacy-v1-metadata-expanded-rev3.v1"
RECEIPT_KEY = "CONTEXT_PROFILE_BASELINE_ROLLOUT_JSON"
RolloutReason = Literal[
    "no_platform_baseline",
    "custom_default",
    "ambiguous_default",
    "successor_collision",
    "baseline_changed",
    "plan_mismatch",
    "invalid_plan_hash",
    "invalid_configuration",
    "organization_unresolved",
    "invalid_selection",
    "invalid_mode",
]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProfileRolloutReference(_Closed):
    id: UUID
    slug: str
    contract_revision: int = Field(gt=0)
    launch_schema_version: Literal["context-profile-launch.v2", "context-profile-launch.v3"]
    contract_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    is_default: bool
    is_active: bool


class BaselineRolloutChanges(_Closed):
    profiles_created: int = 0
    defaults_demoted: int = 0
    existing_contract_revisions_changed: int = 0


class _BaselineRolloutFields(_Closed):
    schema_version: Literal["context_profile_baseline_rollout.v1", "context_profile_baseline_rollout.v2"] = (
        "context_profile_baseline_rollout.v1"
    )
    command: Literal["create_context_profile"] = "create_context_profile"
    operation: Literal["activate-platform-baseline"] = "activate-platform-baseline"
    mode: Literal["plan", "apply"]
    organization_id: UUID
    organization_slug: str
    status: Literal["planned", "applied", "already_active", "refused"]
    reason_code: RolloutReason | None = None
    plan_sha256: str | None = None
    expected_plan_sha256: str | None = None
    predecessor: ProfileRolloutReference | None = None
    successor: ProfileRolloutReference | None = None
    planned_successor_slug: Literal["organization-default-authoring"] = "organization-default-authoring"
    target_launch_schema_version: Literal["context-profile-launch.v3"] = "context-profile-launch.v3"
    gate_enabled: bool
    writes_performed: bool = False
    changes: BaselineRolloutChanges = Field(default_factory=BaselineRolloutChanges)
    deployment_proof: Literal["external_precondition_not_verified_by_command"] = (
        "external_precondition_not_verified_by_command"
    )


class BaselineRolloutReceipt(_BaselineRolloutFields):
    schema_version: Literal["context_profile_baseline_rollout.v1"] = (
        "context_profile_baseline_rollout.v1"
    )


class BaselineRolloutPlan(BaselineRolloutReceipt):
    mode: Literal["plan"] = "plan"


class CanonicalBaselineMatch(_Closed):
    matcher_version: Literal["context-profile-baseline-matcher.v1"] = MATCHER_VERSION
    population: Literal["canonical-v3-metadata.v1"] = "canonical-v3-metadata.v1"


class LegacyExpandedBaselineMatch(_Closed):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    matcher_version: Literal["context-profile-baseline-matcher.v2"]
    population: Literal["legacy-v1-metadata-expanded-rev3.v1"]


class LegacyBaselineRolloutReceipt(_BaselineRolloutFields):
    schema_version: Literal["context_profile_baseline_rollout.v2"] = (
        "context_profile_baseline_rollout.v2"
    )
    status: Literal["planned", "applied", "already_active"]
    reason_code: None = None
    recognition: LegacyExpandedBaselineMatch


class LegacyBaselineRolloutPlan(LegacyBaselineRolloutReceipt):
    mode: Literal["plan"] = "plan"


BaselineMatch = CanonicalBaselineMatch | LegacyExpandedBaselineMatch
RolloutReceipt = BaselineRolloutReceipt | LegacyBaselineRolloutReceipt
RolloutPlan = BaselineRolloutPlan | LegacyBaselineRolloutPlan


class _LegacyActivation(_Closed):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    matcher_version: Literal["context-profile-baseline-matcher.v2"]
    population: Literal["legacy-v1-metadata-expanded-rev3.v1"]
    plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    predecessor_id: str
    predecessor_revision: int = Field(ge=3, le=3)
    predecessor_contract_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _legacy_metadata() -> dict[str, object]:
    # Complete historical 0005_research_engine_surface.POPULATION_A_METADATA.
    # Content recognition grants no claim about the original writer.
    return {
        "provisioned_by": "context_profiles.provisioning.ensure_default_context_profile",
        "provisioning_contract": "context-profile-default.v1",
        "rationale": (
            "Platform baseline so a freshly provisioned organization can pass "
            "strict Context Profile selection and launch readiness without an "
            "operator hand-authoring the launch contract."
        ),
        "surface_binding_rule": "A surface qualifies iff its caller populates context['organization_knowledge'].",
        "authored_prompt_content": (
            "none: description, instructions, constraints and source_overrides "
            "are left at their model defaults because the context pack renderer "
            "emits description and instructions into the model prompt."
        ),
    }


def _exact_json(left: object, right: object) -> bool:
    """Compare JSON types and ordered arrays, refusing non-JSON/nonfinite input."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return (
            all(type(key) is str for key in left)
            and left.keys() == right.keys()
            and all(_exact_json(value, right[key]) for key, value in left.items())
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _exact_json(a, b) for a, b in zip(left, right)
        )
    if type(left) is float:
        return math.isfinite(left) and left == right
    return type(left) in (str, int, bool, type(None)) and left == right


def _legacy_expanded(
    profile: ContextProfile, organization: Organization, *, demoted: bool = False
) -> bool:
    if (
        profile.organization_id != organization.pk
        or type(profile.contract_version) is not int
        or profile.contract_version != 3
    ):
        return False
    expected = ContextProfile(**provisioned_field_values(organization))
    expected.contract_version = 3
    expected.metadata = _legacy_metadata()
    expected.applies_to_surfaces = [
        "sequence_builder", "content_generation", "aria_platform", "research_engine",
    ]
    if demoted:
        expected.is_default = False
    return _exact_json(_content(profile), _content(expected))


def _recognize(profile: ContextProfile, organization: Organization) -> BaselineMatch | None:
    if _untouched(profile, organization):
        return CanonicalBaselineMatch()
    if _legacy_expanded(profile, organization):
        return LegacyExpandedBaselineMatch(
            matcher_version=LEGACY_MATCHER_VERSION, population=LEGACY_POPULATION
        )
    return None


def _recognized_receipt(
    receipt: BaselineRolloutReceipt, match: BaselineMatch
) -> RolloutReceipt:
    if isinstance(match, LegacyExpandedBaselineMatch):
        return LegacyBaselineRolloutReceipt(
            **{**receipt.model_dump(), "schema_version": "context_profile_baseline_rollout.v2"},
            recognition=match,
        )
    return receipt


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode()
    ).hexdigest()


def _content(profile: ContextProfile, *, is_default: bool | None = None) -> dict[str, object]:
    fields = {field: getattr(profile, field) for field in ContextProfile.CONTRACT_FIELDS}
    fields.update(
        contract_version=profile.contract_version,
        created_by_id=profile.created_by_id,
        updated_by_id=profile.updated_by_id,
    )
    if is_default is not None:
        fields["is_default"] = is_default
    return fields


def _reference(profile: ContextProfile) -> ProfileRolloutReference:
    return ProfileRolloutReference(
        id=profile.pk,
        slug=profile.slug,
        contract_revision=profile.contract_version,
        launch_schema_version=profile.launch_requirements["schema_version"],
        contract_sha256=_digest(_content(profile)),
        is_default=profile.is_default,
        is_active=profile.is_active,
    )


def _untouched(
    profile: ContextProfile, organization: Organization, *, demoted: bool = False
) -> bool:
    if type(profile.contract_version) is not int or profile.contract_version not in (1, 2, 3):
        return False
    expected = ContextProfile(**provisioned_field_values(organization))
    expected.contract_version = profile.contract_version
    if demoted:
        expected.is_default = False
    return _content(profile) == _content(expected)


def _plan_hash(
    organization: Organization, rows: list[ContextProfile], match: BaselineMatch | None = None
) -> str:
    target = ContextProfile(**authoring_provisioned_field_values(organization))
    payload: dict[str, object] = {
        "matcher_version": MATCHER_VERSION,
        "organization_id": str(organization.pk),
        "profiles": [{"id": str(row.pk), "content": _content(row)} for row in rows],
        "successor_slot_absent": True,
        "target": _content(target),
    }
    if isinstance(match, LegacyExpandedBaselineMatch):
        payload.update(matcher_version=match.matcher_version, population=match.population)
    return _digest(payload)


def refused_rollout(
    *,
    organization: Organization,
    mode: Literal["plan", "apply"],
    reason: RolloutReason,
    expected_plan_sha256: str | None = None,
) -> BaselineRolloutReceipt:
    try:
        gate = collaborative_authoring_enabled()
    except ContextProfileWriteAdmissionError:
        # A refused receipt cannot assert that an invalid setting is ON.
        gate = False
        reason = "invalid_configuration"
    return BaselineRolloutReceipt(
        mode=mode,
        organization_id=organization.pk,
        organization_slug=organization.slug,
        status="refused",
        reason_code=reason,
        gate_enabled=gate,
        expected_plan_sha256=(expected_plan_sha256 if _valid_hash(expected_plan_sha256) else None),
    )


def _valid_hash(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _read_rows(organization: Organization, using: str) -> list[ContextProfile]:
    return list(
        ContextProfile._base_manager.using(using)
        .select_for_update()
        .filter(
            organization_id=organization.pk,
        )
        .order_by("id")
    )


def _plan(organization: Organization, rows: list[ContextProfile]) -> RolloutPlan:
    try:
        gate = collaborative_authoring_enabled()
    except ContextProfileWriteAdmissionError:
        return BaselineRolloutPlan(
            **refused_rollout(
                organization=organization,
                mode="plan",
                reason="invalid_configuration",
            ).model_dump()
        )
    defaults = [row for row in rows if row.is_default]
    match: BaselineMatch | None = None
    reason: RolloutReason | None = None
    if any(row.slug == AUTHORING_PROFILE_SLUG for row in rows):
        reason = "successor_collision"
    elif len(defaults) > 1:
        reason = "ambiguous_default"
    elif not defaults:
        reason = "no_platform_baseline"
    elif (match := _recognize(defaults[0], organization)) is None:
        reason = "custom_default"
    if reason:
        return BaselineRolloutPlan(
            **refused_rollout(
                organization=organization,
                mode="plan",
                reason=reason,
            ).model_dump()
        )
    planned = BaselineRolloutPlan(
        organization_id=organization.pk,
        organization_slug=organization.slug,
        status="planned",
        gate_enabled=gate,
        plan_sha256=_plan_hash(organization, rows, match),
        predecessor=_reference(defaults[0]),
    )
    if isinstance(match, LegacyExpandedBaselineMatch):
        return LegacyBaselineRolloutPlan(
            **{**planned.model_dump(), "schema_version": "context_profile_baseline_rollout.v2"},
            recognition=match,
        )
    return planned


def plan_platform_baseline_activation(*, organization: Organization) -> RolloutPlan:
    with context_profile_write_unit(organization_id=organization.pk) as using:
        return _plan(organization, _read_rows(organization, using))


def _replay(
    organization: Organization,
    rows: list[ContextProfile],
    expected: str,
) -> RolloutReceipt | None:
    successor = next((row for row in rows if row.slug == AUTHORING_PROFILE_SLUG), None)
    if successor is None:
        return None
    provenance = (
        successor.metadata.get("baseline_activation")
        if isinstance(successor.metadata, dict)
        else None
    )
    reason: RolloutReason = "successor_collision"
    if isinstance(provenance, dict) and provenance.get("plan_sha256") == expected:
        reason = "baseline_changed"
        predecessor = next(
            (row for row in rows if str(row.pk) == provenance.get("predecessor_id")), None
        )
        if predecessor is not None:
            # Stored version dispatches the predicate; a failed v1 replay must
            # never fall through to the new population.
            version = provenance.get("matcher_version")
            match: BaselineMatch
            if version == MATCHER_VERSION:
                match = CanonicalBaselineMatch()
                predecessor_matches = _untouched(predecessor, organization, demoted=True)
            elif version == LEGACY_MATCHER_VERSION:
                match = LegacyExpandedBaselineMatch(
                    matcher_version=LEGACY_MATCHER_VERSION, population=LEGACY_POPULATION
                )
                predecessor_matches = _legacy_expanded(predecessor, organization, demoted=True)
                if not predecessor_matches:
                    return refused_rollout(
                        organization=organization, mode="apply", reason=reason,
                        expected_plan_sha256=expected,
                    )
            else:
                return refused_rollout(
                    organization=organization, mode="apply", reason=reason,
                    expected_plan_sha256=expected,
                )
            expected_provenance = {
                "matcher_version": match.matcher_version,
                "plan_sha256": expected,
                "predecessor_id": str(predecessor.pk),
                "predecessor_revision": predecessor.contract_version,
                "predecessor_contract_sha256": _digest(_content(predecessor, is_default=True)),
            }
            if isinstance(match, LegacyExpandedBaselineMatch):
                expected_provenance["population"] = match.population
            target = ContextProfile(**authoring_provisioned_field_values(organization))
            target.metadata["baseline_activation"] = expected_provenance
            result_matches = provenance == expected_provenance and _content(successor) == _content(target)
            if isinstance(match, LegacyExpandedBaselineMatch):
                result_matches = (
                    _exact_json(provenance, expected_provenance)
                    and _exact_json(_content(successor), _content(target))
                    and successor.organization_id == organization.pk
                )
            if (
                predecessor_matches
                and result_matches
                and [row.pk for row in rows if row.is_default] == [successor.pk]
            ):
                return _recognized_receipt(BaselineRolloutReceipt(
                    mode="apply",
                    organization_id=organization.pk,
                    organization_slug=organization.slug,
                    status="already_active",
                    plan_sha256=expected,
                    expected_plan_sha256=expected,
                    predecessor=_reference(predecessor),
                    successor=_reference(successor),
                    gate_enabled=collaborative_authoring_enabled(),
                ), match)
    return refused_rollout(
        organization=organization, mode="apply", reason=reason, expected_plan_sha256=expected
    )


def apply_platform_baseline_activation(
    *,
    organization: Organization,
    expected_plan_sha256: str,
) -> RolloutReceipt:
    if not _valid_hash(expected_plan_sha256):
        return refused_rollout(organization=organization, mode="apply", reason="invalid_plan_hash")
    try:
        collaborative_authoring_enabled()
    except ContextProfileWriteAdmissionError:
        return refused_rollout(
            organization=organization,
            mode="apply",
            reason="invalid_configuration",
            expected_plan_sha256=expected_plan_sha256,
        )
    with context_profile_write_unit(organization_id=organization.pk) as using:
        rows = _read_rows(organization, using)
        replay = _replay(organization, rows, expected_plan_sha256)
        if replay is not None:
            return replay
        plan = _plan(organization, rows)
        if plan.status == "refused":
            return BaselineRolloutReceipt(
                **{
                    **plan.model_dump(),
                    "mode": "apply",
                    "expected_plan_sha256": expected_plan_sha256,
                }
            )
        if plan.plan_sha256 != expected_plan_sha256:
            return refused_rollout(
                organization=organization,
                mode="apply",
                reason="plan_mismatch",
                expected_plan_sha256=expected_plan_sha256,
            )
        if plan.predecessor is None:
            raise DefaultContextProfileConflict("baseline_changed")
        predecessor_id = plan.predecessor.id
        predecessor = next(row for row in rows if row.pk == predecessor_id)
        match = (
            plan.recognition if isinstance(plan, LegacyBaselineRolloutPlan)
            else CanonicalBaselineMatch()
        )
        values = authoring_provisioned_field_values(organization)
        values["metadata"]["baseline_activation"] = {
            "matcher_version": match.matcher_version,
            "plan_sha256": expected_plan_sha256,
            "predecessor_id": str(predecessor.pk),
            "predecessor_revision": predecessor.contract_version,
            "predecessor_contract_sha256": _digest(_content(predecessor)),
        }
        if isinstance(match, LegacyExpandedBaselineMatch):
            values["metadata"]["baseline_activation"] = _LegacyActivation(
                **values["metadata"]["baseline_activation"], population=match.population
            ).model_dump()
        manager = ContextProfile._base_manager.using(using)
        changed = manager.filter(
            pk=predecessor.pk,
            organization_id=organization.pk,
            is_default=True,
            contract_version=predecessor.contract_version,
        ).update(is_default=False)
        if changed != 1:
            raise DefaultContextProfileConflict("baseline_changed")
        successor = ContextProfile(**values)
        # Avoid ContextProfile.save's broad sibling demotion. The exact guarded
        # predecessor transfer above is the ONLY existing-row write.
        manager.bulk_create([successor])
        predecessor.is_default = False
        return _recognized_receipt(BaselineRolloutReceipt(
            mode="apply",
            organization_id=organization.pk,
            organization_slug=organization.slug,
            status="applied",
            plan_sha256=expected_plan_sha256,
            expected_plan_sha256=expected_plan_sha256,
            predecessor=_reference(predecessor),
            successor=_reference(successor),
            gate_enabled=collaborative_authoring_enabled(),
            writes_performed=True,
            changes=BaselineRolloutChanges(profiles_created=1, defaults_demoted=1),
        ), match)
