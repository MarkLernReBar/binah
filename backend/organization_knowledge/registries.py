"""Versioned, provider-neutral registries for Organization Knowledge.

Provider modules register outward through this public contract.  This module
never imports provider packages, ORM models, or engine/domain records.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{2,119}$")
_VERSION_RE = re.compile(r"^v[1-9][0-9]*$")
_RISK_CLASSES = frozenset({"low", "high"})
_AUTHORITY_TYPES = frozenset({"deterministic_policy", "domain_module", "human"})


class KnowledgeRegistryError(ValueError):
    """Base class for fail-closed registry errors."""


class KnowledgeRegistryConflict(KnowledgeRegistryError):
    """Raised when a key is registered with incompatible configuration."""


class KnowledgeAdmissionDenied(KnowledgeRegistryError):
    """Raised when an acceptance route lacks the required authority."""


class KnowledgeRecoveryUnavailable(KnowledgeRegistryError):
    """Raised when an evidence provider has no enabled recovery operation."""


def _key(value: str, label: str) -> str:
    normalized = str(value or "").strip().lower()
    if not _KEY_RE.fullmatch(normalized):
        raise KnowledgeRegistryError(f"{label} must be a stable snake_case key")
    return normalized


def _version(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if not _VERSION_RE.fullmatch(normalized):
        raise KnowledgeRegistryError("registry version must use vN")
    return normalized


def _keys(values, label: str) -> tuple[str, ...]:
    normalized = tuple(_key(value, label) for value in values)
    if not normalized or len(normalized) != len(set(normalized)):
        raise KnowledgeRegistryError(f"{label} values must be non-empty and unique")
    return normalized


@dataclass(frozen=True)
class EvidenceProviderContract:
    key: str
    version: str
    owner_surface: str
    object_types: tuple[str, ...]
    authority_identifiers: tuple[str, ...]
    freshness_seconds: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _key(self.key, "provider key"))
        object.__setattr__(self, "version", _version(self.version))
        object.__setattr__(self, "owner_surface", _key(self.owner_surface, "owner surface"))
        object.__setattr__(self, "object_types", _keys(self.object_types, "object type"))
        identifiers = _keys(self.authority_identifiers, "authority identifier")
        if "display_name" in identifiers:
            raise KnowledgeRegistryError("display_name cannot be an authority-qualified identifier")
        object.__setattr__(self, "authority_identifiers", identifiers)
        if (
            isinstance(self.freshness_seconds, bool)
            or not isinstance(self.freshness_seconds, int)
            or self.freshness_seconds <= 0
        ):
            raise KnowledgeRegistryError("freshness_seconds must be positive")


@dataclass(frozen=True)
class ClaimInterpretationContract:
    """The closed typed shape of one admitted family of immutable payloads.

    A claim type that names an interpretation contract is validated against
    that family at candidate compilation and accepted publication: an
    unsupported schema version, a structured value, a value that does not
    satisfy its declared type, or a missing predicate is refused rather than
    silently stringified. The family's producer still owns the meaning of its
    keys; this boundary owns only that the declared shape is the registered
    one. ``schema_versions`` are opaque schema identifiers (they contain dots),
    so they are normalized as strings, not as registry keys.
    """

    key: str
    version: str
    schema_versions: tuple[str, ...]
    claim_types: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _key(self.key, "interpretation contract"))
        object.__setattr__(self, "version", _version(self.version))
        versions = tuple(str(value or "").strip() for value in self.schema_versions)
        if not versions or any(not value for value in versions) or len(versions) != len(
            set(versions)
        ):
            raise KnowledgeRegistryError("schema_versions must be non-empty and unique")
        object.__setattr__(self, "schema_versions", versions)
        object.__setattr__(self, "claim_types", _keys(self.claim_types, "claim type"))


#: The closed set of admitted payload families. A family is added here with its
#: producer's contract; it is never inferred at read time from the payload
#: alone, so an unknown shape cannot acquire meaning by resembling a known one.
_CLAIM_INTERPRETATION_CONTRACTS: tuple[ClaimInterpretationContract, ...] = (
    ClaimInterpretationContract(
        key="research_fact",
        version="v1",
        schema_versions=(
            "research_accepted_fact.v1",
            "research_value_node.v1",
            "research_fact_links.v1",
        ),
        claim_types=("research_context_fact",),
    ),
)
INTERPRETATION_CONTRACTS: dict[str, ClaimInterpretationContract] = {
    contract.key: contract for contract in _CLAIM_INTERPRETATION_CONTRACTS
}
DEFAULT_INTERPRETATION_BY_CLAIM_TYPE: dict[str, str] = {
    claim_type: contract.key
    for contract in _CLAIM_INTERPRETATION_CONTRACTS
    for claim_type in contract.claim_types
}


@dataclass(frozen=True)
class ClaimTypeContract:
    key: str
    version: str
    risk_class: str
    owner_surface: str
    interpretation: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _key(self.key, "claim type"))
        object.__setattr__(self, "version", _version(self.version))
        object.__setattr__(self, "owner_surface", _key(self.owner_surface, "owner surface"))
        risk = str(self.risk_class or "").strip().lower()
        if risk not in _RISK_CLASSES:
            raise KnowledgeRegistryError("risk_class must be low or high")
        object.__setattr__(self, "risk_class", risk)
        # A producer may name its family explicitly; the registered default for
        # the claim type applies otherwise, so a family enforced by Organization
        # Knowledge does not depend on every producer re-declaring it.
        interpretation = str(self.interpretation or "").strip().lower()
        if not interpretation:
            interpretation = DEFAULT_INTERPRETATION_BY_CLAIM_TYPE.get(self.key, "")
        if interpretation and interpretation not in INTERPRETATION_CONTRACTS:
            raise KnowledgeRegistryError("claim interpretation contract is not registered")
        object.__setattr__(self, "interpretation", interpretation)


@dataclass(frozen=True)
class AcceptanceAuthorityContract:
    key: str
    version: str
    authority_type: str
    owner_surface: str
    claim_types: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _key(self.key, "acceptance authority"))
        object.__setattr__(self, "version", _version(self.version))
        object.__setattr__(self, "owner_surface", _key(self.owner_surface, "owner surface"))
        authority_type = str(self.authority_type or "").strip().lower()
        if authority_type not in _AUTHORITY_TYPES:
            raise KnowledgeRegistryError("unsupported acceptance authority type")
        object.__setattr__(self, "authority_type", authority_type)
        object.__setattr__(self, "claim_types", _keys(self.claim_types, "claim type"))


@dataclass(frozen=True)
class AcceptedPublisherContract:
    key: str
    version: str
    owner_surface: str
    claim_types: tuple[str, ...]
    authority_keys: tuple[str, ...]
    invalidation_version: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _key(self.key, "publisher"))
        object.__setattr__(self, "version", _version(self.version))
        object.__setattr__(self, "owner_surface", _key(self.owner_surface, "owner surface"))
        object.__setattr__(self, "claim_types", _keys(self.claim_types, "claim type"))
        object.__setattr__(
            self,
            "authority_keys",
            _keys(self.authority_keys, "acceptance authority"),
        )
        object.__setattr__(self, "invalidation_version", _version(self.invalidation_version))


@dataclass(frozen=True)
class OutcomeObserverContract:
    key: str
    version: str
    owner_surface: str
    authoritative_ledger: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", _key(self.key, "outcome observer"))
        object.__setattr__(self, "version", _version(self.version))
        object.__setattr__(self, "owner_surface", _key(self.owner_surface, "owner surface"))
        object.__setattr__(
            self,
            "authoritative_ledger",
            _key(self.authoritative_ledger, "authoritative ledger"),
        )


@dataclass(frozen=True)
class RegistryContribution:
    providers: tuple[EvidenceProviderContract, ...] = ()
    claim_types: tuple[ClaimTypeContract, ...] = ()
    authorities: tuple[AcceptanceAuthorityContract, ...] = ()
    publishers: tuple[AcceptedPublisherContract, ...] = ()
    observers: tuple[OutcomeObserverContract, ...] = ()


@dataclass(frozen=True)
class OrganizationRegistryConfiguration:
    organization_id: str
    provider_keys: tuple[str, ...] = ()
    publisher_keys: tuple[str, ...] = ()
    authority_keys: tuple[str, ...] = ()
    observer_keys: tuple[str, ...] = ()
    version_pins: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        organization_id = str(self.organization_id or "").strip()
        if not organization_id:
            raise KnowledgeRegistryError("organization_id is required")
        object.__setattr__(self, "organization_id", organization_id)
        for field_name in (
            "provider_keys",
            "publisher_keys",
            "authority_keys",
            "observer_keys",
        ):
            values = tuple(
                _key(value, field_name.removesuffix("_keys")) for value in getattr(self, field_name)
            )
            if len(values) != len(set(values)):
                raise KnowledgeRegistryError(f"{field_name} must not contain duplicate keys")
            object.__setattr__(self, field_name, values)
        pins = tuple(
            (_key(key, "registry key"), _version(version)) for key, version in self.version_pins
        )
        pin_keys = tuple(key for key, _version_value in pins)
        if len(pin_keys) != len(set(pin_keys)):
            raise KnowledgeRegistryError("version_pins must not contain duplicate keys")
        enabled_keys = {
            *self.provider_keys,
            *self.publisher_keys,
            *self.authority_keys,
            *self.observer_keys,
        }
        if set(pin_keys) != enabled_keys:
            raise KnowledgeRegistryError(
                "version_pins must exactly cover every enabled registry key"
            )
        object.__setattr__(self, "version_pins", pins)

    def version_for(self, key: str) -> str:
        normalized = _key(key, "registry key")
        return dict(self.version_pins).get(normalized, "")


@dataclass(frozen=True)
class IdentityResolution:
    status: str
    organization_id: str
    provider_key: str
    subject_ref: str = ""
    reason_code: str = ""


@dataclass(frozen=True)
class AdmissionReceipt:
    status: str
    organization_id: str
    publisher_key: str
    claim_type: str
    risk_class: str
    authority_key: str
    authority_type: str
    evidence_hash: str
    candidate_hash: str
    approval_receipt_ref: str = ""


@dataclass(frozen=True)
class ReconciliationReceipt:
    status: str
    organization_id: str
    publisher_key: str
    publisher_version: str
    provider_key: str
    provider_version: str
    source_ref: str
    invalidation_version: str
    event_id: str


class OrganizationKnowledgeRegistry:
    def __init__(self) -> None:
        self.providers: dict[str, EvidenceProviderContract] = {}
        self.claim_types: dict[str, ClaimTypeContract] = {}
        self.authorities: dict[str, AcceptanceAuthorityContract] = {}
        self.publishers: dict[str, AcceptedPublisherContract] = {}
        self.observers: dict[str, OutcomeObserverContract] = {}
        self.provider_health_readers: dict[str, Callable[[str], Mapping[str, Any]]] = {}
        self.provider_recovery_handlers: dict[str, Callable[..., Mapping[str, Any]]] = {}

    def register_provider_health_reader(
        self,
        provider_key: str,
        reader: Callable[[str], Mapping[str, Any]],
    ) -> None:
        key = _key(provider_key, "provider key")
        if key not in self.providers:
            raise KnowledgeRegistryError("provider health reader requires a registered provider")
        existing = self.provider_health_readers.get(key)
        if existing is not None and existing is not reader:
            raise KnowledgeRegistryConflict(f"provider '{key}' has incompatible health readers")
        self.provider_health_readers[key] = reader

    def read_provider_health(self, provider_key: str, organization_id: str) -> Mapping[str, Any]:
        reader = self.provider_health_readers.get(_key(provider_key, "provider key"))
        return dict(reader(str(organization_id))) if reader is not None else {}

    def register_provider_recovery_handler(
        self,
        provider_key: str,
        handler: Callable[..., Mapping[str, Any]],
    ) -> None:
        key = _key(provider_key, "provider key")
        if key not in self.providers:
            raise KnowledgeRegistryError("provider recovery handler requires a registered provider")
        existing = self.provider_recovery_handlers.get(key)
        if existing is not None and existing is not handler:
            raise KnowledgeRegistryConflict(f"provider '{key}' has incompatible recovery handlers")
        self.provider_recovery_handlers[key] = handler

    def recover_provider(
        self,
        provider_key: str,
        *,
        organization: Any,
        actor_id: str,
        idempotency_key: str,
    ) -> Mapping[str, Any]:
        key = _key(provider_key, "provider key")
        if key not in self.providers:
            raise KnowledgeRecoveryUnavailable("evidence provider not found")
        handler = self.provider_recovery_handlers.get(key)
        if handler is None:
            raise KnowledgeRecoveryUnavailable("evidence provider recovery is unavailable")
        return dict(
            handler(
                organization=organization,
                actor_id=str(actor_id),
                idempotency_key=str(idempotency_key),
            )
        )

    @staticmethod
    def _register(target: dict, value) -> None:
        existing = target.get(value.key)
        if existing is not None and existing != value:
            raise KnowledgeRegistryConflict(
                f"registry key '{value.key}' has incompatible configuration"
            )
        target[value.key] = value

    def register(self, contribution: RegistryContribution) -> None:
        snapshot = (
            self.providers.copy(),
            self.claim_types.copy(),
            self.authorities.copy(),
            self.publishers.copy(),
            self.observers.copy(),
        )
        try:
            for provider in contribution.providers:
                self._register(self.providers, provider)
            for claim_type in contribution.claim_types:
                self._register(self.claim_types, claim_type)
            for authority in contribution.authorities:
                self._register(self.authorities, authority)
            for publisher in contribution.publishers:
                self._register(self.publishers, publisher)
            for observer in contribution.observers:
                self._register(self.observers, observer)
            self.validate()
        except Exception:
            (
                self.providers,
                self.claim_types,
                self.authorities,
                self.publishers,
                self.observers,
            ) = snapshot
            raise

    def validate(self) -> None:
        for authority in self.authorities.values():
            if missing := set(authority.claim_types) - set(self.claim_types):
                raise KnowledgeRegistryError(
                    f"authority '{authority.key}' references unknown claims: "
                    + ", ".join(sorted(missing))
                )
        for publisher in self.publishers.values():
            if missing := set(publisher.claim_types) - set(self.claim_types):
                raise KnowledgeRegistryError(
                    f"publisher '{publisher.key}' references unknown claims: "
                    + ", ".join(sorted(missing))
                )
            if missing := set(publisher.authority_keys) - set(self.authorities):
                raise KnowledgeRegistryError(
                    f"publisher '{publisher.key}' references unknown authorities: "
                    + ", ".join(sorted(missing))
                )

    @staticmethod
    def _require_enabled(
        *,
        configuration: OrganizationRegistryConfiguration,
        enabled_keys: tuple[str, ...],
        contract,
        label: str,
        error_type=KnowledgeRegistryError,
    ) -> None:
        if contract.key not in enabled_keys:
            raise error_type(f"{label} is not enabled for this organization")
        if configuration.version_for(contract.key) != contract.version:
            raise error_type(f"{label} version is not enabled for this organization")

    def resolve_identity(
        self,
        *,
        configuration: OrganizationRegistryConfiguration,
        provider_key: str,
        supplied_identifiers: Mapping[str, str],
        candidates: Mapping[str, Mapping[str, str]],
    ) -> IdentityResolution:
        provider = self.providers.get(_key(provider_key, "provider key"))
        if provider is None:
            raise KnowledgeRegistryError("evidence provider is not registered")
        self._require_enabled(
            configuration=configuration,
            enabled_keys=configuration.provider_keys,
            contract=provider,
            label="evidence provider",
        )
        qualified = {
            key: str(supplied_identifiers.get(key) or "").strip()
            for key in provider.authority_identifiers
            if str(supplied_identifiers.get(key) or "").strip()
        }
        if not qualified:
            return IdentityResolution(
                "review_required",
                configuration.organization_id,
                provider.key,
                reason_code="strong_identifier_required",
            )
        matches = [
            subject_ref
            for subject_ref, identifiers in candidates.items()
            if any(
                str(identifiers.get(key) or "").strip() == value for key, value in qualified.items()
            )
        ]
        if len(matches) == 1:
            return IdentityResolution(
                "resolved",
                configuration.organization_id,
                provider.key,
                matches[0],
            )
        return IdentityResolution(
            "review_required" if matches else "not_found",
            configuration.organization_id,
            provider.key,
            reason_code=("ambiguous_identity" if len(matches) > 1 else "identity_not_found"),
        )

    def admit(
        self,
        *,
        configuration: OrganizationRegistryConfiguration,
        publisher_key: str,
        claim_type: str,
        authority_key: str,
        evidence_hash: str,
        candidate_hash: str,
        approval_receipt_ref: str = "",
    ) -> AdmissionReceipt:
        publisher = self.publishers.get(_key(publisher_key, "publisher"))
        claim = self.claim_types.get(_key(claim_type, "claim type"))
        authority = self.authorities.get(_key(authority_key, "acceptance authority"))
        if publisher is None or claim is None or authority is None:
            raise KnowledgeAdmissionDenied("publication route is not registered")
        self._require_enabled(
            configuration=configuration,
            enabled_keys=configuration.publisher_keys,
            contract=publisher,
            label="publisher",
            error_type=KnowledgeAdmissionDenied,
        )
        self._require_enabled(
            configuration=configuration,
            enabled_keys=configuration.authority_keys,
            contract=authority,
            label="acceptance authority",
            error_type=KnowledgeAdmissionDenied,
        )
        if claim.key not in publisher.claim_types or authority.key not in publisher.authority_keys:
            raise KnowledgeAdmissionDenied("publisher is not authorized for this route")
        if claim.key not in authority.claim_types:
            raise KnowledgeAdmissionDenied("authority does not own this claim type")
        if claim.risk_class == "high" and authority.authority_type not in {
            "domain_module",
            "human",
        }:
            raise KnowledgeAdmissionDenied("high-risk claims require domain or human authority")
        approval_ref = str(approval_receipt_ref or "").strip()
        if authority.authority_type == "human" and not approval_ref:
            raise KnowledgeAdmissionDenied("human authority requires an approval receipt")
        evidence = str(evidence_hash or "").strip()
        candidate = str(candidate_hash or "").strip()
        if not evidence or not candidate:
            raise KnowledgeAdmissionDenied(
                "accepted publication requires evidence and candidate hashes"
            )
        return AdmissionReceipt(
            status="accepted",
            organization_id=configuration.organization_id,
            publisher_key=publisher.key,
            claim_type=claim.key,
            risk_class=claim.risk_class,
            authority_key=authority.key,
            authority_type=authority.authority_type,
            evidence_hash=evidence,
            candidate_hash=candidate,
            approval_receipt_ref=approval_ref,
        )

    def observe_outcome(
        self,
        *,
        configuration: OrganizationRegistryConfiguration,
        observer_key: str,
        authoritative_outcome_ref: str,
        idempotency_key: str,
    ) -> dict[str, str | bool]:
        observer = self.observers.get(_key(observer_key, "outcome observer"))
        if observer is None:
            raise KnowledgeRegistryError("outcome observer is not registered")
        self._require_enabled(
            configuration=configuration,
            enabled_keys=configuration.observer_keys,
            contract=observer,
            label="outcome observer",
        )
        outcome_ref = str(authoritative_outcome_ref or "").strip()
        idempotency = str(idempotency_key or "").strip()
        if not outcome_ref or not idempotency:
            raise KnowledgeRegistryError(
                "outcome observation requires authoritative and idempotency references"
            )
        return {
            "organization_id": configuration.organization_id,
            "observer_key": observer.key,
            "observer_version": observer.version,
            "authoritative_ledger": observer.authoritative_ledger,
            "authoritative_outcome_ref": outcome_ref,
            "idempotency_key": idempotency,
            "activates_knowledge": False,
        }

    def reconcile_invalidation(
        self,
        *,
        configuration: OrganizationRegistryConfiguration,
        publisher_key: str,
        provider_key: str,
        source_ref: str,
        invalidation_version: str,
        event_id: str,
    ) -> ReconciliationReceipt:
        publisher = self.publishers.get(_key(publisher_key, "publisher"))
        provider = self.providers.get(_key(provider_key, "provider key"))
        if publisher is None or provider is None:
            raise KnowledgeRegistryError("invalidation route is not registered")
        self._require_enabled(
            configuration=configuration,
            enabled_keys=configuration.publisher_keys,
            contract=publisher,
            label="publisher",
        )
        self._require_enabled(
            configuration=configuration,
            enabled_keys=configuration.provider_keys,
            contract=provider,
            label="evidence provider",
        )
        event_version = _version(invalidation_version)
        if event_version != publisher.invalidation_version:
            raise KnowledgeRegistryError(
                "invalidation event version does not match the publisher contract"
            )
        source = str(source_ref or "").strip()
        event = str(event_id or "").strip()
        if not source or not event:
            raise KnowledgeRegistryError(
                "invalidation reconciliation requires source and event references"
            )
        return ReconciliationReceipt(
            status="invalidate_projection",
            organization_id=configuration.organization_id,
            publisher_key=publisher.key,
            publisher_version=publisher.version,
            provider_key=provider.key,
            provider_version=provider.version,
            source_ref=source,
            invalidation_version=event_version,
            event_id=event,
        )


knowledge_registry = OrganizationKnowledgeRegistry()
