"""Create-only Context Profile defaults and serialized administrative writes.

An existing default is always read back without saving. OFF creation retains
the historical v2 model default; ON creation uses the explicit v3 successor.
Activation of an existing baseline belongs only to baseline_rollout.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
from typing import Any, Iterator, Mapping, NotRequired, TypedDict
from uuid import UUID

from django.db import connections, transaction
from tenancy.connection_manager import current_tenant_db_alias

from .launch_contracts import (
    collaborative_authoring_enabled, launch_schema_version,
    require_profile_write_admission,
)

from users.models import Organization

from .models import ContextProfile, default_launch_requirements
from .selectors import ContextProfileSelectionError, context_profile_requirements
from .tenant_scope import tenant_database_unit_if_unbound

# The reserved slug and name of the platform baseline row. Generic on purpose:
# no tenant, brand, or person appears in a provisioned value.
DEFAULT_PROFILE_SLUG = "organization-default"
DEFAULT_PROFILE_NAME = "Organization Default"

# See "WHICH SURFACES THE PROVISIONED ROW BINDS TO" above. Do not empty: an
# empty list means "all surfaces" to the selector.
DEFAULT_APPLIES_TO_SURFACES = (
    "sequence_builder",
    "content_generation",
    "aria_platform",
    "research_engine",
)

# Empty means "all engines" to ``selectors._validate_profile``, which is what a
# platform baseline wants: it must not pin a tenant to one engine.
DEFAULT_APPLIES_TO_ENGINES: tuple[str, ...] = ()

PROVISIONING_CONTRACT = "context-profile-default.v3"
AUTHORING_PROFILE_SLUG = "organization-default-authoring"
AUTHORING_PROVISIONING_CONTRACT = "context-profile-default.v4"
PROVISIONED_BY = "context_profiles.provisioning.ensure_default_context_profile"


class DefaultContextProfileConflict(RuntimeError):
    """Provisioning refuses to repair existing Context Profile state.

    Carries a stable ``reason_code`` and count-only ``details``, mirroring
    ``selectors.ContextProfileSelectionError``: a refusal an operator or a log
    scraper reads must never carry tenant content.
    """

    def __init__(self, reason_code: str, details: Mapping[str, Any] | None = None):
        self.reason_code = reason_code
        self.details = dict(details or {})
        super().__init__(f"Default Context Profile provisioning refused: {reason_code}.")

    def __str__(self) -> str:
        return f"Default Context Profile provisioning refused: {self.reason_code}."


def _manager(model=ContextProfile):
    """Unscoped manager access, mirroring ``selectors._manager``."""

    return getattr(model, "all_objects", model._base_manager)


def default_context_profiles(organization):
    """Unscoped, deterministically ordered queryset of the org's default rows.

    Public so that readback callers (the ``create_context_profile`` command) can
    inspect default state through the same unscoped manager this module writes
    with, instead of reaching for ``ContextProfile.objects`` and getting
    ``.none()`` under an enabled scoped manager with no tenant context.
    """

    return _manager().filter(organization=organization, is_default=True).order_by("id")


def default_provisioning_metadata() -> dict[str, Any]:
    """Provenance for the provisioned row.

    ``metadata`` is carried by ``to_context_pack_source()`` and is deliberately
    invisible to ``_render_context_profile``, so this is the only field on the
    row where the rationale can be recorded without becoming prompt content.
    """

    return {
        "provisioned_by": PROVISIONED_BY,
        "provisioning_contract": PROVISIONING_CONTRACT,
        "rationale": (
            "Platform baseline so a freshly provisioned organization can pass "
            "strict Context Profile selection and launch readiness without an "
            "operator hand-authoring the launch contract."
        ),
        "surface_binding_rule": (
            "A surface qualifies iff every caller on it that validates the "
            "launch contract populates context['organization_knowledge'] "
            "before model I/O."
        ),
        "authored_prompt_content": (
            "none: description, instructions, constraints and source_overrides "
            "are left at their model defaults because the context pack renderer "
            "emits description and instructions into the model prompt."
        ),
    }


class ProvisionedProfileFields(TypedDict):
    organization: Organization
    name: str
    slug: str
    applies_to_surfaces: list[str]
    applies_to_engines: list[str]
    is_default: bool
    metadata: dict[str, object]
    launch_requirements: NotRequired[dict[str, object]]


def provisioned_field_values(organization: Organization) -> ProvisionedProfileFields:
    """The exact field set written on the create path.

    Every field absent from this mapping is left to its model default. See the
    module docstring: ``launch_requirements`` in particular is a measured
    normalization fixed point and is never restated here.
    """

    return {
        "organization": organization,
        "name": DEFAULT_PROFILE_NAME,
        "slug": DEFAULT_PROFILE_SLUG,
        "applies_to_surfaces": list(DEFAULT_APPLIES_TO_SURFACES),
        "applies_to_engines": list(DEFAULT_APPLIES_TO_ENGINES),
        "is_default": True,
        "metadata": default_provisioning_metadata(),
    }


def _require_normalized_launch_contract(profile: ContextProfile) -> None:
    """Refuse a default whose launch contract is not a v2/v3 fixed point.

    ``context_profile_requirements`` is the runtime normalizer. The field
    default satisfies ``normalize(x) == x``; a stored contract that does not is
    either not a supported version or was hand-authored into a shape the runtime will
    rewrite underneath the operator. Either way it is reported, never rewritten
    here — repairing a launch contract changes what reaches the model and is an
    operator decision.
    """

    try:
        normalized = context_profile_requirements(profile)
    except ContextProfileSelectionError as exc:
        raise DefaultContextProfileConflict(
            "default_launch_contract_unreadable",
            {"reason_count": 1},
        ) from exc
    if normalized != profile.launch_requirements:
        raise DefaultContextProfileConflict(
            "default_launch_contract_not_normalized",
            {"reason_count": 1},
        )


@contextmanager
def context_profile_write_unit(*, organization_id: UUID) -> Iterator[str]:
    """Serialize supported default writers on the native tenant connection.

    A namespaced transaction advisory lock covers the absent-default slot
    independently of whether an organization row exists on this tenant alias.
    Take this mutex before profile locks; never perform external I/O in the unit.
    """
    using = current_tenant_db_alias()
    with tenant_database_unit_if_unbound(organization_id, using=using):
        with transaction.atomic(using=using):
            connection = connections[using]
            if connection.vendor != "postgresql":
                raise DefaultContextProfileConflict("profile_writer_requires_postgresql")
            key = int.from_bytes(hashlib.sha256(
                f"context-profile-default:{organization_id}".encode("ascii")
            ).digest()[:8], "big", signed=True)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])
            # All supported writers acquire existing profile locks in one order,
            # even when a target save will also demote a lower-ID default.
            list(_manager().using(using).select_for_update().filter(
                organization_id=organization_id,
            ).order_by("id").values_list("id", flat=True))
            yield using


def require_default_transfer_admission(*, organization_id: UUID, using: str) -> None:
    """A v2 save must not indirectly demote a stored-v3 default while OFF."""
    enabled = collaborative_authoring_enabled()
    for sibling in _manager().using(using).select_for_update().filter(
        organization_id=organization_id, is_default=True,
    ).order_by("id"):
        schema = launch_schema_version(sibling.launch_requirements)
        require_profile_write_admission(
            stored_schema_version=schema, effective_schema_version=schema,
            authoring_enabled=enabled,
        )


def authoring_provisioned_field_values(organization: Organization) -> ProvisionedProfileFields:
    """Exact v3 baseline; this factory grants no permission to persist it."""
    fields = provisioned_field_values(organization)
    fields["slug"] = AUTHORING_PROFILE_SLUG
    fields["metadata"] = {
        **default_provisioning_metadata(),
        "provisioning_contract": AUTHORING_PROVISIONING_CONTRACT,
    }
    fields["launch_requirements"] = {
        **default_launch_requirements(),
        "schema_version": "context-profile-launch.v3",
        "authoring_required_context_source_keys": [],
    }
    return fields


def ensure_default_context_profile(*, organization) -> tuple[ContextProfile, bool]:
    """Create once under the same mutex as activation and administrative writers."""
    if organization is None or getattr(organization, "pk", None) is None:
        raise DefaultContextProfileConflict("organization_unresolved")
    with context_profile_write_unit(organization_id=organization.pk) as using:
        manager = _manager().using(using)
        existing = manager.select_for_update().filter(
            organization=organization, is_default=True,
        ).order_by("id").first()
        if existing is not None:
            _require_normalized_launch_contract(existing)
            return existing, False
        enabled = collaborative_authoring_enabled()
        fields = (authoring_provisioned_field_values(organization) if enabled
                  else provisioned_field_values(organization))
        if manager.filter(organization=organization, slug=fields["slug"]).exists():
            raise DefaultContextProfileConflict("default_slug_held_by_non_default")
        # Competing supported writers hold the mutex; unexpected integrity
        # errors stay loud and roll back instead of adopting another writer.
        return manager.create(**fields), True
