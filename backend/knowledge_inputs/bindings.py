"""Declared, organization-bound input and output bindings, validated against the registries.

A BINDING IS CONFIGURATION, NOT CODE. A client surface says which registered
evidence providers it may submit for and which accepted outputs it may read back.
The declaration is data held per organization (see :mod:`knowledge_inputs.models`)
and every value in it is checked against a registry that already exists:

* the evidence providers, claim types, authorities and publishers of
  :mod:`organization_knowledge.registries`;
* the operational-consumer profiles of
  :mod:`organization_knowledge.operational_profiles`, when a caller supplies them
  (a client that belongs to a profile is held to that profile's object types);
* the Brain ontology's predicate vocabulary
  (:data:`organization_knowledge.brain_ontology.CORE_PREDICATES`) for typed
  relationship reads.

Nothing is inferred at read time from the payload. A provider key that is not
registered is refused BY NAME, never treated as "probably fine". This module
imports no ORM model, no provider package and no engine record.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from organization_knowledge.brain_ontology import CORE_PREDICATES, OntologyError, resolve_predicate
from organization_knowledge.operational_profiles import OperationalKnowledgeProfile
from organization_knowledge.registries import (
    OrganizationKnowledgeRegistry,
    knowledge_registry,
)

#: The closed set of output kinds a binding may grant. Each names a governed read,
#: never a raw table: a client reads *accepted* facts, *grounded* briefs and
#: *accepted typed* relationships, and nothing non-activating.
OUTPUT_KINDS: tuple[str, ...] = (
    "accepted_fact",
    "grounded_brief",
    "typed_relationship",
)

#: Authority types the registry itself admits for a HIGH-risk claim
#: (``OrganizationKnowledgeRegistry.admit``). Restated here so a binding is
#: refused at declaration time rather than at the first failed admission.
HIGH_RISK_AUTHORITY_TYPES: frozenset[str] = frozenset({"domain_module", "human"})

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{2,119}$")
_VERSION_RE = re.compile(r"^v[1-9][0-9]*$")


class BindingDeclarationError(ValueError):
    """A declared binding is not admissible. The message names the offending field."""


def normalize_key(value: Any, label: str) -> str:
    """A stable snake_case key, or a refusal naming ``label``.

    The rule is the one :mod:`organization_knowledge.registries` and
    :mod:`organization_knowledge.operational_profiles` apply to their own keys, so a
    binding cannot introduce a key shape the registries would refuse later.
    """

    normalized = str(value or "").strip().lower()
    if not _KEY_RE.fullmatch(normalized):
        raise BindingDeclarationError(f"{label} must be a stable snake_case key")
    return normalized


def normalize_version(value: Any, label: str = "version") -> str:
    normalized = str(value or "").strip().lower()
    if not _VERSION_RE.fullmatch(normalized):
        raise BindingDeclarationError(f"{label} must use vN")
    return normalized


def normalize_key_list(values: Sequence[Any] | None, label: str, *, required: bool = True) -> tuple[str, ...]:
    """Normalized, de-duplicated-free key tuple. Order is preserved, duplicates refused."""

    normalized = tuple(str(value or "").strip().lower() for value in (values or ()))
    if any(not value for value in normalized):
        raise BindingDeclarationError(f"{label} must not contain blank values")
    if len(normalized) != len(set(normalized)):
        raise BindingDeclarationError(f"{label} must not contain duplicate values")
    if required and not normalized:
        raise BindingDeclarationError(f"{label} must not be empty")
    return normalized


def _provider(registry: OrganizationKnowledgeRegistry, provider_key: str):
    provider = registry.providers.get(provider_key)
    if provider is None:
        raise BindingDeclarationError(
            f"evidence provider '{provider_key}' is not registered"
        )
    return provider


def require_provider_object_types(
    registry: OrganizationKnowledgeRegistry,
    provider_keys: Sequence[str],
    object_types: Sequence[str],
) -> tuple:
    """Every declared object type must be published by one of the declared providers.

    Same rule, same refusal, as ``OperationalKnowledgeProfile._require_providers``:
    a binding that names an object type no provider produces would read as
    coverage while covering nothing.
    """

    providers = tuple(_provider(registry, key) for key in provider_keys)
    supported: set[str] = set()
    for provider in providers:
        supported.update(provider.object_types)
    if missing := set(object_types) - supported:
        raise BindingDeclarationError(
            "evidence providers do not cover object types: " + ", ".join(sorted(missing))
        )
    return providers


def publisher_for_claim_type(
    registry: OrganizationKnowledgeRegistry,
    claim_type: str,
    surface_key: str,
):
    """The one publisher that may accept ``claim_type`` for ``surface_key``.

    The resolution mirrors ``platform_service_handlers._publisher_key``: an exact
    publisher key beats a surface match, and a surface must resolve to exactly
    one publisher or the route is ambiguous and refused. A claim type no
    publisher accepts is knowledge nothing may activate, which a binding must not
    advertise.
    """

    direct = registry.publishers.get(surface_key)
    if direct is not None and claim_type in direct.claim_types:
        return direct
    matches = [
        publisher
        for publisher in registry.publishers.values()
        if publisher.owner_surface == surface_key and claim_type in publisher.claim_types
    ]
    if not matches:
        raise BindingDeclarationError(
            f"claim type '{claim_type}' has no registered publisher for surface "
            f"'{surface_key}'"
        )
    if len(matches) > 1:
        raise BindingDeclarationError(
            f"claim type '{claim_type}' resolves to more than one publisher for surface "
            f"'{surface_key}'"
        )
    return matches[0]


def require_admissible_claims(
    registry: OrganizationKnowledgeRegistry,
    claim_types: Sequence[str],
    surface_key: str,
) -> None:
    """Each claim type must be registered, publishable by this surface, and own an authority.

    The HIGH-risk rule is the registry's own (``admit``): a high-risk claim needs a
    domain-module or human authority, so a binding that names one without such an
    authority is refused here rather than at the first admission attempt.
    """

    for claim_type in claim_types:
        claim = registry.claim_types.get(claim_type)
        if claim is None:
            raise BindingDeclarationError(f"claim type '{claim_type}' is not registered")
        publisher = publisher_for_claim_type(registry, claim_type, surface_key)
        authorities = []
        for key in publisher.authority_keys:
            authority = registry.authorities.get(key)
            if authority is None:
                # A publisher naming an unregistered authority is a broken registry;
                # ``validate`` refuses it too, but a binding check that KeyError'd
                # here would report a crash rather than the key at fault.
                raise BindingDeclarationError(
                    f"publisher '{publisher.key}' names unregistered authority '{key}'"
                )
            if claim_type in authority.claim_types:
                authorities.append(authority)
        if not authorities:
            raise BindingDeclarationError(
                f"publisher '{publisher.key}' has no authority that owns '{claim_type}'"
            )
        if claim.risk_class == "high" and not any(
            authority.authority_type in HIGH_RISK_AUTHORITY_TYPES for authority in authorities
        ):
            raise BindingDeclarationError(
                f"claim type '{claim_type}' is high risk and needs a domain-module or human "
                "authority; no publisher authority qualifies"
            )


def normalize_relationship_types(values: Sequence[Any] | None) -> tuple[str, ...]:
    """The declared typed-relationship predicates, each validated by the ontology.

    Only CORE predicates are admissible in a binding. A ``tenant:`` predicate
    resolves only against a declared core parent, and a binding has no place to
    carry that parent, so a tenant term is refused by name -- with the ontology's
    own message naming the core parent it should be read through. Widening this
    needs the binding contract to carry parents, which is a contract change rather
    than a per-tenant value.
    """

    normalized = normalize_key_list(values, "relationship_types", required=False)
    for predicate in normalized:
        try:
            resolve_predicate(predicate)
        except OntologyError as exc:
            # A ``tenant:`` term lands here because the ontology requires a declared
            # core parent and a binding carries no place for one. The ontology's own
            # message names that parent requirement, so it is passed through rather
            # than restated with a different wording.
            raise BindingDeclarationError(
                f"relationship type '{predicate}' is not an admissible Brain predicate: {exc}"
            ) from exc
        if predicate not in CORE_PREDICATES:
            raise BindingDeclarationError(
                f"relationship type '{predicate}' is not a core predicate"
            )
    return normalized


@dataclass(frozen=True)
class InputBindingDeclaration:
    """What one client surface may submit, bound to one organization."""

    key: str
    version: str
    surface_key: str
    provider_keys: tuple[str, ...]
    object_types: tuple[str, ...]
    claim_types: tuple[str, ...]

    def validate(
        self,
        registry: OrganizationKnowledgeRegistry = knowledge_registry,
        *,
        profiles: Sequence[OperationalKnowledgeProfile] = (),
    ) -> "InputBindingDeclaration":
        require_provider_object_types(registry, self.provider_keys, self.object_types)
        require_admissible_claims(registry, self.claim_types, self.surface_key)
        for profile in profiles:
            _require_profile_coverage(profile, registry, self.provider_keys, self.object_types)
        return self


@dataclass(frozen=True)
class OutputBindingDeclaration:
    """What one client surface may read back, bound to one organization."""

    key: str
    version: str
    surface_key: str
    output_kinds: tuple[str, ...]
    object_types: tuple[str, ...]
    claim_types: tuple[str, ...]
    relationship_types: tuple[str, ...] = ()
    grounding_provider_keys: tuple[str, ...] = ()

    def validate(
        self,
        registry: OrganizationKnowledgeRegistry = knowledge_registry,
        *,
        profiles: Sequence[OperationalKnowledgeProfile] = (),
    ) -> "OutputBindingDeclaration":
        unknown = set(self.output_kinds) - set(OUTPUT_KINDS)
        if unknown:
            raise BindingDeclarationError(
                "output_kinds are not a governed read: " + ", ".join(sorted(unknown))
            )
        require_admissible_claims(registry, self.claim_types, self.surface_key)
        if "typed_relationship" in self.output_kinds and not self.relationship_types:
            raise BindingDeclarationError(
                "a typed_relationship read must declare at least one relationship type"
            )
        if "typed_relationship" not in self.output_kinds and self.relationship_types:
            raise BindingDeclarationError(
                "relationship types are declared without a typed_relationship read"
            )
        if "grounded_brief" in self.output_kinds:
            if not self.grounding_provider_keys:
                raise BindingDeclarationError(
                    "a grounded_brief read must declare the providers that ground the brief"
                )
            require_provider_object_types(
                registry,
                self.grounding_provider_keys,
                self.object_types,
            )
        elif self.grounding_provider_keys:
            raise BindingDeclarationError(
                "grounding providers are declared without a grounded_brief read"
            )
        for profile in profiles:
            _require_profile_coverage(
                profile,
                registry,
                self.grounding_provider_keys or self.claim_provider_keys(registry),
                self.object_types,
            )
        return self

    def claim_provider_keys(self, registry: OrganizationKnowledgeRegistry) -> tuple[str, ...]:
        """The providers whose evidence backs the claim types this binding reads.

        Derived from the registered publishers rather than declared twice: the
        publisher that accepts a claim type names the surface, and the providers
        on that surface produce its evidence. A claim type with no publisher was
        already refused by :meth:`validate`.
        """

        keys: list[str] = []
        for claim_type in self.claim_types:
            publisher = publisher_for_claim_type(registry, claim_type, self.surface_key)
            keys.extend(
                provider.key
                for provider in registry.providers.values()
                if provider.owner_surface == publisher.owner_surface
            )
        return tuple(dict.fromkeys(keys))


def _require_profile_coverage(
    profile: OperationalKnowledgeProfile,
    registry: OrganizationKnowledgeRegistry,
    provider_keys: Sequence[str],
    object_types: Sequence[str],
) -> None:
    """A binding inside a consumer profile may not exceed that profile's coverage."""

    profile_types = {
        object_type for route in profile.publication_routes for object_type in route.object_types
    }
    if uncovered := set(object_types) - profile_types:
        raise BindingDeclarationError(
            f"object types are outside operational profile '{profile.key}': "
            + ", ".join(sorted(uncovered))
        )
    profile_providers = {
        provider_key for route in profile.publication_routes for provider_key in route.provider_keys
    }
    if uncovered := set(provider_keys) - profile_providers:
        raise BindingDeclarationError(
            f"providers are outside operational profile '{profile.key}': "
            + ", ".join(sorted(uncovered))
        )


def input_declaration_from_payload(
    payload: Mapping[str, Any],
    registry: OrganizationKnowledgeRegistry = knowledge_registry,
    *,
    profiles: Sequence[OperationalKnowledgeProfile] = (),
) -> InputBindingDeclaration:
    """Build and validate an input declaration from a wire payload."""

    if not isinstance(payload, Mapping):
        raise BindingDeclarationError("declaration must be an object")
    declaration = InputBindingDeclaration(
        key=normalize_key(payload.get("key"), "key"),
        version=normalize_version(payload.get("version")),
        surface_key=normalize_key(payload.get("surface_key"), "surface_key"),
        provider_keys=normalize_key_list(payload.get("provider_keys"), "provider_keys"),
        object_types=normalize_key_list(payload.get("object_types"), "object_types"),
        claim_types=normalize_key_list(payload.get("claim_types"), "claim_types"),
    )
    return declaration.validate(registry, profiles=profiles)


def output_declaration_from_payload(
    payload: Mapping[str, Any],
    registry: OrganizationKnowledgeRegistry = knowledge_registry,
    *,
    profiles: Sequence[OperationalKnowledgeProfile] = (),
) -> OutputBindingDeclaration:
    """Build and validate an output declaration from a wire payload."""

    if not isinstance(payload, Mapping):
        raise BindingDeclarationError("declaration must be an object")
    declaration = OutputBindingDeclaration(
        key=normalize_key(payload.get("key"), "key"),
        version=normalize_version(payload.get("version")),
        surface_key=normalize_key(payload.get("surface_key"), "surface_key"),
        output_kinds=normalize_key_list(payload.get("output_kinds"), "output_kinds"),
        object_types=normalize_key_list(payload.get("object_types"), "object_types"),
        claim_types=normalize_key_list(payload.get("claim_types"), "claim_types"),
        relationship_types=normalize_relationship_types(payload.get("relationship_types")),
        grounding_provider_keys=normalize_key_list(
            payload.get("grounding_provider_keys"),
            "grounding_provider_keys",
            required=False,
        ),
    )
    return declaration.validate(registry, profiles=profiles)


__all__ = [
    "BindingDeclarationError",
    "HIGH_RISK_AUTHORITY_TYPES",
    "InputBindingDeclaration",
    "OUTPUT_KINDS",
    "OutputBindingDeclaration",
    "input_declaration_from_payload",
    "normalize_key",
    "normalize_key_list",
    "normalize_relationship_types",
    "normalize_version",
    "output_declaration_from_payload",
    "publisher_for_claim_type",
    "require_admissible_claims",
    "require_provider_object_types",
]
