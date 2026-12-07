"""Strict, tenant-scoped Context Profile selection for enabled runtimes."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any, Mapping

from django.db.models import Q

from .models import ContextProfile
# Public legacy imports remain available at their original selector path.
from .launch_contracts import LAUNCH_REQUIREMENTS_SCHEMA_V2  # noqa: F401
from .launch_contracts import normalize_knowledge_context_contract  # noqa: F401
from .launch_contracts import (
    AuthoringLaunchValidator,
    ContextProfileLaunchV3,
    ContextProfileWriteAdmissionError,
    CurrentAuthoringAuthority,
    EffectiveLaunchRequirements,
    LaunchPurpose,
    _AuthoringLaunchBinding,
    _require_operation_set,
    _validate_authority_shape,
    collaborative_authoring_enabled,
    ContextProfileSelectionError,
    _KNOWLEDGE_BUDGET_LIMITS,
    _MAX_TIME_HORIZON_SECONDS,
    _positive_number,
    _stable_text,
    parse_launch_contract,
)
from .tenant_scope import bound_organization_leg

_DIMENSION_FILTER_KEYS = {"include", "exclude", "inherit_unscoped"}
_SOURCE_RULE_KEYS = {"eligible", "required", "suppressed", "weights"}
_CONFLICT_POLICY_KEYS = {"on_unresolved", "precedence"}
_SOURCE_SELECTOR_PREFIXES = {"publisher", "authority", "claim_type", "source_type"}
_UNRESOLVED_CONFLICT_POLICIES = {"return_partial", "deny", "interrupt_for_review"}
_SCOPE_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,119}$")
_EXPLICIT_PROFILE_REQUEST_RE = re.compile(
    r"\A\s*(?:please\s+)?"
    r"(?:use|switch(?:\s+me)?\s+to|work\s+(?:from|in|with))\s+"
    r"(?:the\s+)?(?P<label>[a-z0-9][a-z0-9 ._-]{0,179}?)\s+"
    r"(?P<kind>profile|brain)\b",
    re.IGNORECASE,
)
_ADDITIONAL_PROFILE_REQUEST_RE = re.compile(
    r"\b(?:please\s+)?"
    r"(?:use|switch(?:\s+me)?\s+to|work\s+(?:from|in|with))\s+"
    r"(?:the\s+)?(?P<label>[a-z0-9][a-z0-9 ._-]{0,179}?)\s+"
    r"(?P<kind>profile|brain)\b",
    re.IGNORECASE,
)


def _names_the_company_brain(match: re.Match[str]) -> bool:
    """True when "<...> company brain" names the Company Brain, never a profile.

    "Company Brain" is the product's name for the organization's published
    knowledge (ADR 0008). "Use what our Company Brain says about our product"
    asks to use that knowledge. Read as a profile directive, its label was "what
    our Company", no profile matched, and the Builder run failed (W1 B-S3).
    """

    words = match.group("label").split()
    return (
        match.group("kind").casefold() == "brain"
        and bool(words)
        and words[-1].casefold() == "company"
    )


def _manager(model):
    return getattr(model, "all_objects", model._base_manager)


def _binding_values(profile: ContextProfile, field_name: str) -> list[str]:
    raw = getattr(profile, field_name, [])
    if not isinstance(raw, list) or any(not isinstance(value, str) for value in raw):
        raise ContextProfileSelectionError("context_profile_unreadable")
    return [value.strip() for value in raw if value.strip()]


def _scope_token(value: Any, *, field: str) -> str:
    token = str(value or "").strip().lower().replace(" ", "_")
    if not _SCOPE_TOKEN_RE.fullmatch(token):
        raise ContextProfileSelectionError("context_profile_unreadable")
    return token


def _dimension_map(value: Any, *, field: str) -> dict[str, list[str]]:
    if not isinstance(value, Mapping) or len(value) > 32:
        raise ContextProfileSelectionError("context_profile_unreadable")
    normalized: dict[str, list[str]] = {}
    for raw_key in sorted(value):
        key = _scope_token(raw_key, field=f"{field}.key")
        raw_values = value[raw_key]
        if (
            not isinstance(raw_values, list)
            or len(raw_values) > 50
            or any(not isinstance(item, str) for item in raw_values)
        ):
            raise ContextProfileSelectionError("context_profile_unreadable")
        values = sorted(
            {
                _scope_token(item, field=f"{field}.{key}")
                for item in raw_values
                if str(item or "").strip()
            }
        )
        if values:
            normalized[key] = values
    return normalized


def normalize_dimension_filters(value: Any) -> dict[str, Any]:
    """Normalize the closed generic dimension lens used by knowledge retrieval."""

    if value in (None, {}):
        value = {"include": {}, "exclude": {}, "inherit_unscoped": True}
    if not isinstance(value, Mapping) or set(value) != _DIMENSION_FILTER_KEYS:
        raise ContextProfileSelectionError("context_profile_unreadable")
    if not isinstance(value.get("inherit_unscoped"), bool):
        raise ContextProfileSelectionError("context_profile_unreadable")
    include = _dimension_map(value.get("include"), field="dimension_filters.include")
    exclude = _dimension_map(value.get("exclude"), field="dimension_filters.exclude")
    for key, values in include.items():
        if set(values) & set(exclude.get(key, [])):
            raise ContextProfileSelectionError("context_profile_unreadable")
    return {
        "include": include,
        "exclude": exclude,
        "inherit_unscoped": value["inherit_unscoped"],
    }


def _source_selector(value: Any) -> str:
    raw = str(value or "").strip().lower()
    prefix, separator, identifier = raw.partition(":")
    if separator != ":" or prefix not in _SOURCE_SELECTOR_PREFIXES:
        raise ContextProfileSelectionError("context_profile_unreadable")
    return f"{prefix}:{_scope_token(identifier, field='source_selector')}"


def normalize_source_rules(
    value: Any,
    *,
    legacy_weights: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize source selection without granting access or activation authority."""

    if value in (None, {}):
        value = {"eligible": [], "required": [], "suppressed": [], "weights": {}}
    if not isinstance(value, Mapping) or set(value) != _SOURCE_RULE_KEYS:
        raise ContextProfileSelectionError("context_profile_unreadable")
    normalized_lists: dict[str, list[str]] = {}
    for key in ("eligible", "required", "suppressed"):
        raw = value.get(key)
        if (
            not isinstance(raw, list)
            or len(raw) > 100
            or any(not isinstance(item, str) for item in raw)
        ):
            raise ContextProfileSelectionError("context_profile_unreadable")
        normalized_lists[key] = sorted({_source_selector(item) for item in raw})
    if set(normalized_lists["required"]) & set(normalized_lists["suppressed"]):
        raise ContextProfileSelectionError("context_profile_unreadable")
    raw_weights = value.get("weights")
    if not isinstance(raw_weights, Mapping) or len(raw_weights) > 100:
        raise ContextProfileSelectionError("context_profile_unreadable")
    weights: dict[str, float] = {}
    for raw_selector, raw_weight in raw_weights.items():
        if (
            isinstance(raw_weight, bool)
            or not isinstance(raw_weight, (int, float))
            or raw_weight < 0
            or raw_weight > 1
        ):
            raise ContextProfileSelectionError("context_profile_unreadable")
        weights[_source_selector(raw_selector)] = float(raw_weight)
    for raw_key, raw_weight in sorted(dict(legacy_weights or {}).items()):
        selector = (
            _source_selector(raw_key)
            if ":" in str(raw_key)
            else f"source_type:{_scope_token(raw_key, field='source_weights')}"
        )
        weights.setdefault(selector, float(raw_weight))
    return {**normalized_lists, "weights": dict(sorted(weights.items()))}


def normalize_conflict_policy(value: Any) -> dict[str, Any]:
    """Normalize explicit conflict precedence and fail-closed tie behavior."""

    if value in (None, {}):
        value = {"on_unresolved": "return_partial", "precedence": ["freshness", "weight"]}
    if not isinstance(value, Mapping) or set(value) != _CONFLICT_POLICY_KEYS:
        raise ContextProfileSelectionError("context_profile_unreadable")
    on_unresolved = str(value.get("on_unresolved") or "").strip()
    if on_unresolved not in _UNRESOLVED_CONFLICT_POLICIES:
        raise ContextProfileSelectionError("context_profile_unreadable")
    raw_precedence = value.get("precedence")
    if (
        not isinstance(raw_precedence, list)
        or len(raw_precedence) > 100
        or any(not isinstance(item, str) for item in raw_precedence)
    ):
        raise ContextProfileSelectionError("context_profile_unreadable")
    precedence: list[str] = []
    for raw_item in raw_precedence:
        item = str(raw_item or "").strip().lower()
        normalized = item if item in {"freshness", "weight"} else _source_selector(item)
        if normalized not in precedence:
            precedence.append(normalized)
    return {"on_unresolved": on_unresolved, "precedence": precedence}


def context_profile_selection_lens(profile: ContextProfile) -> dict[str, Any]:
    """Compile one profile's complete, trusted knowledge-selection contract."""

    requirements = context_profile_requirements(profile)
    knowledge = requirements["knowledge_context"]
    return {
        "schema_version": "context-profile-lens.v1",
        "dimensions": normalize_dimension_filters(profile.dimension_filters),
        "sources": normalize_source_rules(
            profile.source_rules,
            legacy_weights=knowledge["source_weights"],
        ),
        "conflicts": normalize_conflict_policy(profile.conflict_policy),
    }


def resolve_explicit_context_profile_request(
    *,
    organization,
    engine_key: str,
    surface_key: str,
    user_text: str,
) -> str:
    """Resolve only an explicit persisted-user-text profile directive.

    The caller decides whether to inherit a prior server-side session binding.
    Arbitrary request JSON and model-produced tool arguments never enter here.
    """

    bounded_text = str(user_text or "")[:10_000]
    match = _EXPLICIT_PROFILE_REQUEST_RE.match(bounded_text)
    if match is None:
        return ""
    # Checked before the Company Brain return: a real directive after an opening
    # Company Brain phrase stays ambiguous, as it was, and is never dropped.
    if any(
        not _names_the_company_brain(extra)
        for extra in _ADDITIONAL_PROFILE_REQUEST_RE.finditer(bounded_text[match.end() :])
    ):
        raise ContextProfileSelectionError("context_profile_ambiguous")
    if _names_the_company_brain(match):
        return ""
    if organization is None:
        raise ContextProfileSelectionError("context_profile_missing")
    label = " ".join(match.group("label").strip().lower().split())
    slug_label = re.sub(r"[^a-z0-9]+", "-", label).strip("-")
    matches: list[ContextProfile] = []
    for profile in _eligible_active_profiles(
        organization, engine_key=engine_key, surface_key=surface_key
    ):
        normalized_name = " ".join(str(profile.name or "").strip().lower().split())
        normalized_slug = str(profile.slug or "").strip().lower()
        if label == normalized_name or label == normalized_slug or slug_label == normalized_slug:
            matches.append(profile)
    if not matches:
        raise ContextProfileSelectionError("context_profile_missing")
    if len(matches) != 1:
        raise ContextProfileSelectionError("context_profile_ambiguous")
    return matches[0].slug


def _eligible_active_profiles(
    organization, *, engine_key: str, surface_key: str
) -> list[ContextProfile]:
    """The organization's active profiles this engine and surface may use."""

    # The bind covers the read only. The list is evaluated inside the leg, so
    # no statement on the bound table runs after the bind ends.
    with bound_organization_leg(organization) as alias:
        active_profiles = list(
            _manager(ContextProfile)
            .using(alias)
            .filter(organization=organization, is_active=True)
        )
    eligible: list[ContextProfile] = []
    for profile in active_profiles:
        try:
            _validate_profile(
                profile,
                engine_key=str(engine_key or "").strip(),
                surface_key=str(surface_key or "").strip(),
            )
        except ContextProfileSelectionError:
            continue
        eligible.append(profile)
    return eligible


def explicit_context_profile_label(user_text: str) -> str:
    """The profile name an opening directive asks for, as the operator wrote it, or ""."""

    match = _EXPLICIT_PROFILE_REQUEST_RE.match(str(user_text or "")[:10_000])
    if match is None or _names_the_company_brain(match):
        return ""
    return " ".join(match.group("label").split())


def context_profile_names(*, organization, engine_key: str, surface_key: str) -> list[str]:
    """The names of the profiles an operator can choose here, sorted for reading."""

    names = {
        " ".join(str(profile.name or "").split()) or str(profile.slug)
        for profile in _eligible_active_profiles(
            organization, engine_key=engine_key, surface_key=surface_key
        )
    }
    return sorted(names, key=str.casefold)


def context_profile_requirements(profile: ContextProfile) -> dict[str, Any]:
    """Normalize a closed v2/v3 policy through the shared legacy parser."""
    return parse_launch_contract(profile.launch_requirements).model_dump()


def resolved_knowledge_context_binding(
    profile: ContextProfile,
    *,
    requested_intent: str = "",
    requested_limits: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind intent/profile and apply the strictest platform/profile/request limits."""

    requirements = context_profile_requirements(profile)
    binding = dict(requirements["knowledge_context"])
    request = dict(requested_limits or {})
    requested_budgets = request.get("budgets")
    if requested_budgets is not None and not isinstance(requested_budgets, Mapping):
        raise ContextProfileSelectionError("context_profile_unreadable")
    enforced_budgets = {}
    for key, platform_maximum in _KNOWLEDGE_BUDGET_LIMITS.items():
        candidates = [
            float(platform_maximum),
            float(binding["budgets"][key]),
        ]
        if isinstance(requested_budgets, Mapping) and key in requested_budgets:
            candidates.append(
                float(
                    _positive_number(
                        requested_budgets[key],
                        maximum=float(platform_maximum),
                    )
                )
            )
        value = min(candidates)
        enforced_budgets[key] = int(value) if key != "max_cost_usd" else value
    horizons = [
        int(binding["time_horizon_seconds"]),
        _MAX_TIME_HORIZON_SECONDS,
    ]
    if "time_horizon_seconds" in request:
        horizons.append(
            int(
                _positive_number(
                    request["time_horizon_seconds"],
                    maximum=_MAX_TIME_HORIZON_SECONDS,
                )
            )
        )
    resolved = {
        **binding,
        "intent": (
            _stable_text(requested_intent, field="intent", maximum=200)
            if str(requested_intent or "").strip()
            else binding["intent"]
        ),
        "time_horizon_seconds": min(horizons),
        "budgets": enforced_budgets,
        "context_profile_key": profile.slug,
        "context_profile_revision": profile.contract_version,
        "source_weights_snapshot": dict(binding["source_weights"]),
        "selection_lens": context_profile_selection_lens(profile),
    }
    checksum_payload = json.dumps(
        resolved,
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    resolved["checksum"] = hashlib.sha256(checksum_payload).hexdigest()
    return resolved


def _validate_profile(
    profile: ContextProfile,
    *,
    engine_key: str,
    surface_key: str,
) -> ContextProfile:
    if not profile.is_active:
        raise ContextProfileSelectionError("context_profile_inactive")
    engine_bindings = _binding_values(profile, "applies_to_engines")
    if engine_bindings and engine_key not in engine_bindings:
        raise ContextProfileSelectionError("context_profile_engine_mismatch")
    surface_bindings = _binding_values(profile, "applies_to_surfaces")
    if surface_bindings and surface_key not in surface_bindings:
        raise ContextProfileSelectionError("context_profile_surface_mismatch")

    context_profile_requirements(profile)
    context_profile_selection_lens(profile)
    return profile


def _requested_profile(organization, requested_key: str) -> ContextProfile | None:
    """Read the one profile a slug or UUID names, under the organization's bind.

    The connection-keyed leg (``tenant_scope.bound_organization_leg``) passes
    through a caller's bind for the same organization and binds otherwise, so
    the row is fetched inside whatever scope the caller already holds rather
    than under a second, unrelated one.
    """

    lookup = Q(slug=requested_key)
    try:
        lookup |= Q(id=uuid.UUID(requested_key))
    except (TypeError, ValueError, AttributeError):
        # A non-UUID requested key is still a valid slug lookup.
        lookup = Q(slug=requested_key)
    with bound_organization_leg(organization) as alias:
        return (
            _manager(ContextProfile)
            .using(alias)
            .filter(organization=organization)
            .filter(lookup)
            .first()
        )


def _active_default_profiles(organization) -> list[ContextProfile]:
    """Read the organization's active default profiles, under its bind."""

    with bound_organization_leg(organization) as alias:
        return list(
            _manager(ContextProfile)
            .using(alias)
            .filter(organization=organization, is_default=True, is_active=True)
            .order_by("id")
        )


def require_context_profile(
    *,
    organization,
    engine_key: str,
    surface_key: str,
    requested=None,
    requested_revision: int | None = None,
) -> ContextProfile:
    """Select exactly one eligible tenant profile or raise a stable typed error."""
    engine = str(engine_key or "").strip()
    surface = str(surface_key or "").strip()
    if organization is None or not engine or not surface:
        raise ContextProfileSelectionError("context_profile_unreadable")

    requested_key = str(requested or "").strip()
    if requested_key:
        profile = _requested_profile(organization, requested_key)
        if profile is None:
            raise ContextProfileSelectionError("context_profile_missing")
        profile = _validate_profile(profile, engine_key=engine, surface_key=surface)
        if requested_revision is not None:
            if isinstance(requested_revision, bool) or not isinstance(
                requested_revision, int
            ):
                raise ContextProfileSelectionError("context_profile_unreadable")
            if profile.contract_version != requested_revision:
                raise ContextProfileSelectionError("context_profile_revision_mismatch")
        return profile

    candidates = []
    for profile in _active_default_profiles(organization):
        engines = _binding_values(profile, "applies_to_engines")
        surfaces = _binding_values(profile, "applies_to_surfaces")
        if (not engines or engine in engines) and (not surfaces or surface in surfaces):
            candidates.append(profile)
    if not candidates:
        raise ContextProfileSelectionError("context_profile_missing")
    if len(candidates) > 1:
        raise ContextProfileSelectionError(
            "context_profile_ambiguous", {"candidate_count": len(candidates)}
        )
    return _validate_profile(candidates[0], engine_key=engine, surface_key=surface)


def _current_authoring_authority(
    profile: ContextProfile, *, engine_key: str, surface_key: str,
    authoring_binding: _AuthoringLaunchBinding,
    authoring_validator: AuthoringLaunchValidator,
) -> CurrentAuthoringAuthority:
    if (
        type(authoring_binding) is not _AuthoringLaunchBinding
        or any(not hasattr(authoring_binding, field) for field in (
            "identity", "profile_binding", "permitted_operations", "initial_lifecycle_phase"
        ))
        or not isinstance(authoring_validator, AuthoringLaunchValidator)
        or not engine_key or not surface_key
    ):
        raise ContextProfileSelectionError("context_profile_authoring_invalid")
    try:
        enabled = collaborative_authoring_enabled()
    except ContextProfileWriteAdmissionError as exc:
        raise ContextProfileSelectionError(exc.reason_code) from exc
    if not enabled:
        raise ContextProfileSelectionError("context_profile_authoring_disabled")
    current = authoring_validator.current_authority()
    _validate_authority_shape(current)
    _require_operation_set(authoring_binding.permitted_operations)
    identity = current.identity
    if (
        authoring_binding.identity != identity
        or authoring_binding.profile_binding != current.profile_binding
        or identity.organization_id != profile.organization_id
        or identity.profile_id != profile.pk
        or identity.profile_revision != profile.contract_version
        or identity.engine_key != engine_key or identity.surface_key != surface_key
        or not current.admitted_operations <= authoring_binding.permitted_operations
    ):
        raise ContextProfileSelectionError("context_profile_authoring_invalid")
    _validate_profile(profile, engine_key=engine_key, surface_key=surface_key)
    return current


def resolve_launch_requirements(
    profile: ContextProfile, *, engine_key: str = "", surface_key: str = "",
    authoring_binding: _AuthoringLaunchBinding | None = None,
    authoring_validator: AuthoringLaunchValidator | None = None,
) -> EffectiveLaunchRequirements:
    contract = parse_launch_contract(profile.launch_requirements)
    purpose: LaunchPurpose = "operational"
    sources = contract.required_context_source_keys
    if authoring_binding is not None or authoring_validator is not None:
        if authoring_binding is None or authoring_validator is None:
            raise ContextProfileSelectionError("context_profile_authoring_invalid")
        _current_authoring_authority(
            profile, engine_key=engine_key, surface_key=surface_key,
            authoring_binding=authoring_binding, authoring_validator=authoring_validator,
        )
        purpose = "collaborative_authoring"
        if isinstance(contract, ContextProfileLaunchV3):
            sources = contract.authoring_required_context_source_keys
    return EffectiveLaunchRequirements(
        schema_version=contract.schema_version, purpose=purpose,
        required_context_source_keys=tuple(sources), profile_id=profile.pk,
        profile_revision=profile.contract_version,
    )


def require_authoring_operation(
    *, profile: ContextProfile, engine_key: str, surface_key: str,
    authoring_binding: _AuthoringLaunchBinding,
    authoring_validator: AuthoringLaunchValidator, operation_name: str,
) -> None:
    current = _current_authoring_authority(
        profile, engine_key=engine_key, surface_key=surface_key,
        authoring_binding=authoring_binding, authoring_validator=authoring_validator,
    )
    if operation_name not in current.admitted_operations:
        raise ContextProfileSelectionError("context_profile_authoring_operation_denied")
