"""Typed operational-consumer profiles for Organization Knowledge.

The platform service owns these provider-neutral contract shapes. Domain
surfaces instantiate them without adding a second registry, store, or
admission path.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .registries import KnowledgeRegistryError, OrganizationKnowledgeRegistry

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{2,119}$")
_VERSION_RE = re.compile(r"^v[1-9][0-9]*$")
_STALE_BEHAVIORS = frozenset({"deny", "live_read_required", "partial"})
_CONFLICT_DISPOSITIONS = frozenset({"deny", "partial", "review_required"})


def _key(value: str, label: str) -> str:
    normalized = str(value or "").strip().lower()
    if not _KEY_RE.fullmatch(normalized):
        raise KnowledgeRegistryError(f"{label} must be a stable snake_case key")
    return normalized


def _version(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if not _VERSION_RE.fullmatch(normalized):
        raise KnowledgeRegistryError("profile version must use vN")
    return normalized


def _keys(values: tuple[str, ...], label: str) -> tuple[str, ...]:
    normalized = tuple(_key(value, label) for value in values)
    if not normalized or len(normalized) != len(set(normalized)):
        raise KnowledgeRegistryError(f"{label} values must be non-empty and unique")
    return normalized


@dataclass(frozen=True)
class IdentityAnchorContract:
    """One domain-owned identity in an ordered operational identity chain."""

    key: str
    canonical_identifier: str
    authority_identifiers: tuple[str, ...]
    parent_key: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _key(self.key, "identity anchor"))
        object.__setattr__(
            self,
            "canonical_identifier",
            _key(self.canonical_identifier, "canonical identifier"),
        )
        identifiers = _keys(self.authority_identifiers, "authority identifier")
        if "display_name" in identifiers:
            raise KnowledgeRegistryError("display_name cannot be an authority-qualified identifier")
        object.__setattr__(self, "authority_identifiers", identifiers)
        parent = str(self.parent_key or "").strip()
        object.__setattr__(
            self,
            "parent_key",
            _key(parent, "parent identity anchor") if parent else "",
        )


@dataclass(frozen=True)
class AcceptedPublicationRouteContract:
    """Maps evidence roles to the one accepted-publication admission door."""

    key: str
    version: str
    object_types: tuple[str, ...]
    provider_keys: tuple[str, ...]
    claim_types: tuple[str, ...]
    authority_key: str
    publisher_key: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _key(self.key, "publication route"))
        object.__setattr__(self, "version", _version(self.version))
        object.__setattr__(self, "object_types", _keys(self.object_types, "object type"))
        object.__setattr__(
            self,
            "provider_keys",
            _keys(self.provider_keys, "evidence provider"),
        )
        object.__setattr__(self, "claim_types", _keys(self.claim_types, "claim type"))
        object.__setattr__(
            self,
            "authority_key",
            _key(self.authority_key, "acceptance authority"),
        )
        object.__setattr__(
            self,
            "publisher_key",
            _key(self.publisher_key, "accepted publisher"),
        )


@dataclass(frozen=True)
class LiveReadContract:
    """Declares a bounded current-state read without moving fact authority."""

    key: str
    version: str
    owner_module: str
    object_types: tuple[str, ...]
    provider_keys: tuple[str, ...]
    capability_key: str
    freshness_seconds: int
    stale_behavior: str
    conflict_disposition: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _key(self.key, "live read"))
        object.__setattr__(self, "version", _version(self.version))
        object.__setattr__(self, "owner_module", _key(self.owner_module, "owner module"))
        object.__setattr__(self, "object_types", _keys(self.object_types, "object type"))
        object.__setattr__(
            self,
            "provider_keys",
            _keys(self.provider_keys, "evidence provider"),
        )
        object.__setattr__(
            self,
            "capability_key",
            _key(self.capability_key, "live read capability"),
        )
        if (
            isinstance(self.freshness_seconds, bool)
            or not isinstance(self.freshness_seconds, int)
            or self.freshness_seconds <= 0
        ):
            raise KnowledgeRegistryError("freshness_seconds must be positive")
        stale_behavior = str(self.stale_behavior or "").strip().lower()
        if stale_behavior not in _STALE_BEHAVIORS:
            raise KnowledgeRegistryError("unsupported stale behavior")
        object.__setattr__(self, "stale_behavior", stale_behavior)
        conflict_disposition = str(self.conflict_disposition or "").strip().lower()
        if conflict_disposition not in _CONFLICT_DISPOSITIONS:
            raise KnowledgeRegistryError("unsupported conflict disposition")
        object.__setattr__(self, "conflict_disposition", conflict_disposition)

    def freshness_disposition(self, *, age_seconds: int) -> str:
        if isinstance(age_seconds, bool) or not isinstance(age_seconds, int):
            raise KnowledgeRegistryError("age_seconds must be an integer")
        if age_seconds < 0:
            raise KnowledgeRegistryError("age_seconds cannot be negative")
        return "fresh" if age_seconds <= self.freshness_seconds else self.stale_behavior


@dataclass(frozen=True)
class AggregateReadContract:
    """Declares a module-owned population read with explicit coverage."""

    key: str
    version: str
    owner_module: str
    capability_key: str
    object_type: str
    numerator_field: str
    denominator_field: str
    as_of_field: str
    required_dimensions: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _key(self.key, "aggregate read"))
        object.__setattr__(self, "version", _version(self.version))
        object.__setattr__(self, "owner_module", _key(self.owner_module, "owner module"))
        object.__setattr__(
            self,
            "capability_key",
            _key(self.capability_key, "aggregate capability"),
        )
        object.__setattr__(self, "object_type", _key(self.object_type, "object type"))
        object.__setattr__(
            self,
            "numerator_field",
            _key(self.numerator_field, "numerator field"),
        )
        object.__setattr__(
            self,
            "denominator_field",
            _key(self.denominator_field, "denominator field"),
        )
        if self.numerator_field == self.denominator_field:
            raise KnowledgeRegistryError("aggregate numerator and denominator fields must differ")
        object.__setattr__(self, "as_of_field", _key(self.as_of_field, "as-of field"))
        object.__setattr__(
            self,
            "required_dimensions",
            _keys(self.required_dimensions, "aggregate dimension"),
        )


@dataclass(frozen=True)
class OperationalKnowledgeProfile:
    """A consumer configuration validated against the shared registries."""

    key: str
    version: str
    identity_chain: tuple[IdentityAnchorContract, ...]
    publication_routes: tuple[AcceptedPublicationRouteContract, ...]
    live_reads: tuple[LiveReadContract, ...]
    aggregate_reads: tuple[AggregateReadContract, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _key(self.key, "operational profile"))
        object.__setattr__(self, "version", _version(self.version))
        for label, values in (
            ("identity anchor", self.identity_chain),
            ("publication route", self.publication_routes),
            ("live read", self.live_reads),
            ("aggregate read", self.aggregate_reads),
        ):
            keys = tuple(value.key for value in values)
            if not keys or len(keys) != len(set(keys)):
                raise KnowledgeRegistryError(
                    f"{label} contracts must be non-empty and uniquely keyed"
                )
        seen_identity_keys: set[str] = set()
        for anchor in self.identity_chain:
            if anchor.parent_key and anchor.parent_key not in seen_identity_keys:
                raise KnowledgeRegistryError(
                    "identity parents must precede children in the canonical chain"
                )
            seen_identity_keys.add(anchor.key)

    def validate(self, registry: OrganizationKnowledgeRegistry) -> None:
        """Fail closed when a profile references an absent or incompatible route."""

        for route in self.publication_routes:
            publisher = registry.publishers.get(route.publisher_key)
            authority = registry.authorities.get(route.authority_key)
            if publisher is None or authority is None:
                raise KnowledgeRegistryError(f"publication route '{route.key}' is not registered")
            if route.authority_key not in publisher.authority_keys:
                raise KnowledgeRegistryError(
                    f"publisher '{publisher.key}' does not allow '{authority.key}'"
                )
            if missing := set(route.claim_types) - set(publisher.claim_types):
                raise KnowledgeRegistryError(
                    f"publication route '{route.key}' references unsupported claims: "
                    + ", ".join(sorted(missing))
                )
            if missing := set(route.claim_types) - set(authority.claim_types):
                raise KnowledgeRegistryError(
                    f"authority '{authority.key}' does not own claims: "
                    + ", ".join(sorted(missing))
                )
            self._require_providers(registry, route.provider_keys, route.object_types)

        for live_read in self.live_reads:
            providers = self._require_providers(
                registry,
                live_read.provider_keys,
                live_read.object_types,
            )
            if live_read.freshness_seconds > min(
                provider.freshness_seconds for provider in providers
            ):
                raise KnowledgeRegistryError(
                    f"live read '{live_read.key}' exceeds provider freshness"
                )

        identity_types = {anchor.key for anchor in self.identity_chain}
        configured_types = {
            object_type for route in self.publication_routes for object_type in route.object_types
        }
        if missing := identity_types - configured_types:
            raise KnowledgeRegistryError(
                "identity chain lacks an accepted publication route for: "
                + ", ".join(sorted(missing))
            )

    @staticmethod
    def _require_providers(
        registry: OrganizationKnowledgeRegistry,
        provider_keys: tuple[str, ...],
        object_types: tuple[str, ...],
    ) -> tuple:
        providers = []
        supported_types: set[str] = set()
        for provider_key in provider_keys:
            provider = registry.providers.get(provider_key)
            if provider is None:
                raise KnowledgeRegistryError(
                    f"evidence provider '{provider_key}' is not registered"
                )
            providers.append(provider)
            supported_types.update(provider.object_types)
        if missing := set(object_types) - supported_types:
            raise KnowledgeRegistryError(
                "evidence providers do not cover object types: " + ", ".join(sorted(missing))
            )
        return tuple(providers)
