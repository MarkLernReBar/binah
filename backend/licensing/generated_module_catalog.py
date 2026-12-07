"""Generated, declaration-only licensing catalog for scaffolded modules.

This whole file is the deterministic code-generation seam. It must stay safe to
import without Django setup, database access, or network access.
"""

from __future__ import annotations

from dataclasses import dataclass


class GeneratedModuleCatalogError(ValueError):
    """Raised when generated licensing metadata is incomplete or ambiguous."""


@dataclass(frozen=True)
class GeneratedModuleLicenseDeclaration:
    module_key: str
    entitlement_key: str
    label: str
    meter_key: str | None
    monthly_limit: int | None
    default_plan_enabled: bool = False
    default_module_enabled: bool = False
    allowed_roles: tuple[str, ...] = ()
    usage_operation: str = ""


GENERATED_MODULE_LICENSE_DECLARATIONS: tuple[GeneratedModuleLicenseDeclaration, ...] = (
    # EMPTY, AND DELIBERATELY KEPT AS AN EMPTY TUPLE RATHER THAN DELETED. The
    # source generated one declaration per module whose licence is sold as an
    # add-on (pricing rules, quotes, renewals, SKU catalog), each with its own
    # meter. This product sells none of those modules, and an add-on row for a
    # module that does not exist would either grant nothing and be reported as a
    # licence, or (worse) be the only entitlement standing between a tenant and a
    # 404. The validator, the row projection and the meter projection stay
    # because the first real add-on will need them, and they are exercised by an
    # empty catalog today: no duplicates, no meters, no rows.
)

def _required_string(value: object, *, field: str, module_key: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise GeneratedModuleCatalogError(
            f"generated module {module_key!r} {field} must be a trimmed non-empty string"
        )
    return value


def validate_generated_module_catalog(
    declarations: tuple[
        GeneratedModuleLicenseDeclaration, ...
    ] = GENERATED_MODULE_LICENSE_DECLARATIONS,
) -> tuple[GeneratedModuleLicenseDeclaration, ...]:
    """Validate and canonically order generated declarations, failing closed."""

    if not isinstance(declarations, tuple):
        raise GeneratedModuleCatalogError("generated module declarations must be a tuple")
    seen: dict[str, set[str]] = {
        "module_key": set(),
        "entitlement_key": set(),
        "meter_key": set(),
    }
    validated: list[GeneratedModuleLicenseDeclaration] = []
    for index, declaration in enumerate(declarations):
        if not isinstance(declaration, GeneratedModuleLicenseDeclaration):
            raise GeneratedModuleCatalogError(
                f"generated module declaration {index} has an unknown declaration type"
            )
        module_key = _required_string(
            declaration.module_key,
            field="module_key",
            module_key=f"row {index}",
        )
        _required_string(
            declaration.entitlement_key,
            field="entitlement_key",
            module_key=module_key,
        )
        _required_string(declaration.label, field="label", module_key=module_key)
        if not isinstance(declaration.default_plan_enabled, bool):
            raise GeneratedModuleCatalogError(
                f"generated module {module_key!r} default_plan_enabled must be a boolean"
            )
        if declaration.default_plan_enabled:
            raise GeneratedModuleCatalogError(
                f"generated module {module_key!r} default_plan_enabled must be false"
            )
        if not isinstance(declaration.default_module_enabled, bool):
            raise GeneratedModuleCatalogError(
                f"generated module {module_key!r} default_module_enabled must be a boolean"
            )
        if declaration.default_module_enabled:
            raise GeneratedModuleCatalogError(
                f"generated module {module_key!r} default_module_enabled must be false"
            )
        if not isinstance(declaration.allowed_roles, tuple) or any(
            not isinstance(role, str) or not role or role.strip() != role
            for role in declaration.allowed_roles
        ):
            raise GeneratedModuleCatalogError(
                f"generated module {module_key!r} allowed_roles must be a tuple of trimmed strings"
            )
        if len(declaration.allowed_roles) != len(set(declaration.allowed_roles)):
            raise GeneratedModuleCatalogError(
                f"generated module {module_key!r} allowed_roles must not contain duplicates"
            )
        if not isinstance(declaration.usage_operation, str):
            raise GeneratedModuleCatalogError(
                f"generated module {module_key!r} usage_operation must be a string"
            )
        if declaration.meter_key is None:
            if declaration.monthly_limit is not None:
                raise GeneratedModuleCatalogError(
                    f"generated module {module_key!r} monthly_limit requires meter_key"
                )
            if declaration.usage_operation:
                raise GeneratedModuleCatalogError(
                    f"generated module {module_key!r} usage_operation requires meter_key"
                )
        else:
            _required_string(declaration.meter_key, field="meter_key", module_key=module_key)
            _required_string(
                declaration.usage_operation,
                field="usage_operation",
                module_key=module_key,
            )
            if (
                not isinstance(declaration.monthly_limit, int)
                or isinstance(declaration.monthly_limit, bool)
                or declaration.monthly_limit <= 0
            ):
                raise GeneratedModuleCatalogError(
                    f"generated module {module_key!r} metered declarations require a positive monthly_limit"
                )

        values = {
            "module_key": declaration.module_key,
            "entitlement_key": declaration.entitlement_key,
        }
        if declaration.meter_key is not None:
            values["meter_key"] = declaration.meter_key
        for field, value in values.items():
            if value in seen[field]:
                raise GeneratedModuleCatalogError(
                    f"duplicate {field} mapping {value!r} in generated module catalog"
                )
            seen[field].add(value)
        validated.append(declaration)
    return tuple(sorted(validated, key=lambda declaration: declaration.module_key))


def generated_feature_rows(
    declarations: tuple[
        GeneratedModuleLicenseDeclaration, ...
    ] = GENERATED_MODULE_LICENSE_DECLARATIONS,
) -> list[tuple[str, str, str | None, bool, int | None]]:
    """Project generated declarations into the standard licensing row shape."""

    return [
        (
            declaration.entitlement_key,
            declaration.label,
            declaration.meter_key,
            declaration.default_plan_enabled,
            declaration.monthly_limit,
        )
        for declaration in validate_generated_module_catalog(declarations)
    ]


def generated_meter_to_capability(
    declarations: tuple[
        GeneratedModuleLicenseDeclaration, ...
    ] = GENERATED_MODULE_LICENSE_DECLARATIONS,
) -> dict[str, str]:
    """Return the unique generated meter-to-entitlement projection."""

    return {
        declaration.meter_key: declaration.entitlement_key
        for declaration in validate_generated_module_catalog(declarations)
        if declaration.meter_key is not None
    }
