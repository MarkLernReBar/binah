"""Canonical, read-only module and engine availability decisions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from rest_framework.permissions import SAFE_METHODS, BasePermission

from .control_plane_read_model import runtime_behavior_flag
from .models import EngineEnablement, FeatureFlag, ModuleEnablement
from .module_manifest import ModuleManifest, load_module_manifests
from .registry import ENGINE_MANIFEST, get_architecture
from .tenant_binding import bound_organization_leg_for_read


@dataclass(frozen=True)
class FeatureGateDecision:
    """Stable availability projection shared by APIs and entitlement payloads."""

    canonical_module_key: str
    canonical_engine_key: str
    allowed: bool
    read_allowed: bool
    write_allowed: bool
    module_status: str
    engine_status: str
    reason_code: str
    detail: str

    @property
    def code(self) -> str:
        """Backward-compatible short name for the stable reason code."""

        return self.reason_code


_ALLOWED_DETAIL = "The requested surface is enabled."
_REASON_DETAILS = {
    "allowed": _ALLOWED_DETAIL,
    "invalid_action": "The feature gate action must be read or write.",
    "missing_requirement": "The view does not declare a module or engine requirement.",
    "unknown_module": "The requested module is not declared in the canonical manifest.",
    "unknown_engine": "The requested engine is not declared in the architecture registry.",
    "ambiguous_engine_context": "The module belongs to multiple engines, so an engine run is required.",
    "no_enabled_engine_context": "None of the engines that declare this module permit access.",
    "engine_module_mismatch": "The selected engine does not declare the requested module.",
    "module_draft": "The requested module is still in draft.",
    "module_disabled": "The requested module is disabled.",
    "module_deprecated": "The requested module is deprecated.",
    "engine_draft": "The requested engine is still in draft.",
    "engine_disabled": "The requested engine is disabled.",
    "engine_deprecated": "The requested engine is deprecated.",
    "engine_paused_write": "The requested engine is paused and permits read access only.",
    "feature_flag_missing": "A required runtime feature flag is not configured.",
    "feature_flag_not_enabled": "A required runtime feature flag is not enabled.",
}


def _decision(
    *,
    canonical_module_key: str = "",
    canonical_engine_key: str = "",
    allowed: bool,
    read_allowed: bool,
    write_allowed: bool,
    module_status: str = "not_required",
    engine_status: str = "not_required",
    reason_code: str,
) -> FeatureGateDecision:
    return FeatureGateDecision(
        canonical_module_key=canonical_module_key,
        canonical_engine_key=canonical_engine_key,
        allowed=allowed,
        read_allowed=read_allowed,
        write_allowed=write_allowed,
        module_status=module_status,
        engine_status=engine_status,
        reason_code=reason_code,
        detail=_REASON_DETAILS[reason_code],
    )


def _canonical_module(
    requested_key: str,
    manifests: Mapping[str, ModuleManifest],
) -> tuple[str, ModuleManifest | None]:
    if requested_key in manifests:
        return requested_key, manifests[requested_key]
    for canonical_key, manifest in manifests.items():
        if requested_key in tuple(getattr(manifest, "aliases", ())):
            return canonical_key, manifest
    return "", None


def _module_status(
    *,
    organization: Any,
    canonical_key: str,
    manifest: ModuleManifest,
    enablement_model: Any,
) -> str:
    aliases = tuple(getattr(manifest, "aliases", ()))
    queryset = enablement_model.objects.filter(
        organization=organization,
        module_key__in=(canonical_key, *aliases),
    )
    # BOUND LEAF. This helper reads an org-bearing table. Its only call sites sit
    # inside ``resolve_feature_gate``, which binds nothing, so the read used to
    # run with no live ``app.org_id``. The leg names the caller's own
    # organization and leaves the connection no worse than it found it. An
    # injected repository is not a database read, so it takes the pass-through.
    with bound_organization_leg_for_read(organization, queryset):
        try:
            rows = list(queryset)
        except TypeError:
            # Preserve compatibility with QuerySet-like injected repositories.
            return (
                str(enablement_model.Status.ENABLED)
                if queryset.exists()
                else str(enablement_model.Status.DISABLED)
            )
        by_key = {str(row.module_key): row for row in rows}
        selected = by_key.get(canonical_key)
        if selected is None:
            selected = next((by_key.get(alias) for alias in aliases if alias in by_key), None)
        if selected is not None:
            return str(selected.status)
        return (
            str(enablement_model.Status.ENABLED)
            if bool(getattr(manifest, "default_enabled", False))
            else str(enablement_model.Status.DISABLED)
        )


def _legacy_architecture_module_status(
    *,
    organization: Any,
    module_key: str,
    enablement_model: Any,
) -> str:
    """Preserve default-on behavior for architecture modules not yet manifest-backed."""

    queryset = enablement_model.objects.filter(
        organization=organization,
        module_key=module_key,
    )
    with bound_organization_leg_for_read(organization, queryset):
        row = queryset.first()
        if row is not None:
            return str(row.status)
        return str(enablement_model.Status.ENABLED)


def _engine_status(*, organization: Any, engine_key: str, contract: Any) -> str:
    queryset = EngineEnablement.objects.filter(
        organization=organization,
        engine_key=engine_key,
    )
    with bound_organization_leg_for_read(organization, queryset):
        row = queryset.first()
        if row is not None:
            return str(row.status)
        manifest_declaration = ENGINE_MANIFEST.engines.get(engine_key)
        default_enabled = (
            bool(manifest_declaration.default_enabled)
            if manifest_declaration is not None
            else bool(getattr(contract, "default_enabled", True))
        )
        return (
            str(EngineEnablement.Status.ENABLED)
            if default_enabled
            else str(EngineEnablement.Status.DISABLED)
        )


def _status_access(*, status: str, resource: str) -> tuple[bool, bool, str]:
    if status == "enabled":
        return True, True, "allowed"
    if resource == "engine" and status == "paused":
        return True, False, "engine_paused_write"
    reason = f"{resource}_{status}"
    if reason not in _REASON_DETAILS:
        reason = f"{resource}_disabled"
    return False, False, reason


def _required_engine_flag_access(
    *,
    organization: Any,
    actor: Any,
    engine_key: str,
    contract: Any,
) -> tuple[bool, str]:
    for requirement in tuple(getattr(contract, "feature_flag_requirements", ())):
        flag_key = str(requirement.get("flag_key", "") or "").strip()
        if not flag_key:
            continue
        target_type = str(
            requirement.get("target_type", FeatureFlag.TargetType.ENGINE)
            or FeatureFlag.TargetType.ENGINE
        ).strip()
        target_key = str(requirement.get("target_key", engine_key) or engine_key).strip()
        required_status = str(
            requirement.get("required_status", FeatureFlag.Status.ENABLED)
            or FeatureFlag.Status.ENABLED
        ).strip()
        default_status = str(requirement.get("default_status", "") or "").strip()
        selected = runtime_behavior_flag(
            organization=organization,
            flag_key=flag_key,
            user=actor,
            target_type=target_type,
            target_key=target_key,
        )
        if selected is None:
            if default_status == required_status:
                continue
            return False, "feature_flag_missing"
        if str(selected.status) != required_status:
            return False, "feature_flag_not_enabled"
    return True, "allowed"


def default_engine_key_for_module(module_key: str) -> str:
    """Return the sole engine that declares a module dependency, if one exists."""

    normalized_module_key = str(module_key or "").strip()
    if not normalized_module_key:
        return ""
    candidates = tuple(
        engine.key
        for engine in get_architecture().engines.values()
        if normalized_module_key in engine.module_dependencies
    )
    return str(candidates[0]) if len(candidates) == 1 else ""


def resolve_feature_gate(
    *,
    organization: Any,
    actor: Any = None,
    user: Any = None,
    module_key: str = "",
    engine_key: str = "",
    action: str = "read",
    manifests: Mapping[str, ModuleManifest] | None = None,
    module_enablement_model: Any = ModuleEnablement,
    require_engine_context: bool = False,
) -> FeatureGateDecision:
    """Resolve module, engine, and required runtime-flag availability without writes."""

    requested_module = str(module_key or "").strip()
    requested_engine = str(engine_key or "").strip()
    selected_actor = actor if actor is not None else user
    normalized_action = str(action or "").strip().lower()
    if normalized_action not in {"read", "write"}:
        return _decision(
            allowed=False,
            read_allowed=False,
            write_allowed=False,
            reason_code="invalid_action",
        )
    if organization is None or not (requested_module or requested_engine):
        return _decision(
            allowed=False,
            read_allowed=False,
            write_allowed=False,
            reason_code="missing_requirement",
        )

    loaded_manifests = manifests if manifests is not None else load_module_manifests()
    canonical_module_key = ""
    module_status = "not_required"
    module_read = module_write = True
    module_reason = "allowed"
    if requested_module:
        canonical_module_key, manifest = _canonical_module(requested_module, loaded_manifests)
        if manifest is None:
            architecture_module = get_architecture().modules.get(requested_module)
            if architecture_module is None:
                return _decision(
                    allowed=False,
                    read_allowed=False,
                    write_allowed=False,
                    reason_code="unknown_module",
                )
            canonical_module_key = str(architecture_module.key)
            module_status = _legacy_architecture_module_status(
                organization=organization,
                module_key=canonical_module_key,
                enablement_model=module_enablement_model,
            )
        else:
            module_status = _module_status(
                organization=organization,
                canonical_key=canonical_module_key,
                manifest=manifest,
                enablement_model=module_enablement_model,
            )
        module_read, module_write, module_reason = _status_access(
            status=module_status,
            resource="module",
        )

    engine_context_reason = ""
    if canonical_module_key and not requested_engine:
        candidate_engine_keys = tuple(
            engine.key
            for engine in get_architecture().engines.values()
            if canonical_module_key in engine.module_dependencies
        )
        if len(candidate_engine_keys) == 1:
            requested_engine = str(candidate_engine_keys[0])
        elif require_engine_context and len(candidate_engine_keys) > 1:
            if normalized_action == "write":
                engine_context_reason = "ambiguous_engine_context"
            elif not any(
                resolve_feature_gate(
                    organization=organization,
                    actor=selected_actor,
                    engine_key=engine_key,
                    action="read",
                    manifests=loaded_manifests,
                ).read_allowed
                for engine_key in candidate_engine_keys
            ):
                engine_context_reason = "no_enabled_engine_context"

    canonical_engine_key = ""
    engine_status = "not_required"
    engine_read = engine_write = True
    engine_reason = "allowed"
    flag_allowed = True
    flag_reason = "allowed"
    if requested_engine:
        architecture = get_architecture()
        contract = architecture.engines.get(requested_engine)
        if contract is None:
            return _decision(
                canonical_module_key=canonical_module_key,
                module_status=module_status,
                allowed=False,
                read_allowed=False,
                write_allowed=False,
                reason_code="unknown_engine",
            )
        canonical_engine_key = str(contract.key)
        if canonical_module_key and canonical_module_key not in contract.module_dependencies:
            engine_context_reason = "engine_module_mismatch"
        engine_status = _engine_status(
            organization=organization,
            engine_key=canonical_engine_key,
            contract=contract,
        )
        engine_read, engine_write, engine_reason = _status_access(
            status=engine_status,
            resource="engine",
        )
        flag_allowed, flag_reason = _required_engine_flag_access(
            organization=organization,
            actor=selected_actor,
            engine_key=canonical_engine_key,
            contract=contract,
        )

    read_allowed = module_read and engine_read and flag_allowed and not engine_context_reason
    write_allowed = module_write and engine_write and flag_allowed and not engine_context_reason
    allowed = read_allowed if normalized_action == "read" else write_allowed
    if not module_read or (normalized_action == "write" and not module_write):
        reason_code = module_reason
    elif engine_context_reason:
        reason_code = engine_context_reason
    elif not engine_read or (normalized_action == "write" and not engine_write):
        reason_code = engine_reason
    elif not flag_allowed:
        reason_code = flag_reason
    else:
        reason_code = "allowed"
    return _decision(
        canonical_module_key=canonical_module_key,
        canonical_engine_key=canonical_engine_key,
        allowed=allowed,
        read_allowed=read_allowed,
        write_allowed=write_allowed,
        module_status=module_status,
        engine_status=engine_status,
        reason_code=reason_code,
    )


class ManifestFeaturePermission(BasePermission):
    """Apply a view's canonical module/engine declaration to the request method."""

    message = "This surface is not enabled for your organization."

    def has_permission(self, request: Any, view: Any) -> bool:
        actor = getattr(request, "user", None)
        profile = getattr(actor, "profile", None)
        organization = getattr(profile, "organization", None)
        action = "read" if request.method in SAFE_METHODS else "write"
        decision = resolve_feature_gate(
            organization=organization,
            actor=actor,
            module_key=str(getattr(view, "required_module_key", "") or ""),
            engine_key=str(getattr(view, "required_engine_key", "") or ""),
            action=action,
        )
        self.message = {
            "code": decision.reason_code,
            "detail": decision.detail,
        }
        return decision.allowed
