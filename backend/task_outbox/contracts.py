from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar, Literal, Mapping, TypeAlias
from uuid import UUID

from django.db import models


class WorkLane(models.TextChoices):
    INTERACTIVE = "interactive", "Interactive"
    DEFAULT_BATCH = "default-batch", "Default batch"
    HEAVY_RENDER = "heavy-render", "Heavy render"
    CRM_IO = "crm-io", "CRM I/O"
    EMAIL_IO = "email-io", "Email I/O"
    BEAT_FANOUT = "beat-fanout", "Beat fan-out"


class AdmissionClass(models.TextChoices):
    """Who started a piece of outbox work, as ``enqueue_work`` admits it.

    The class decides how much of a lane's per-org pending cap the work may
    fill (``task_outbox.enqueue.BACKGROUND_PENDING_SHARE``). It is not stored on
    the row. It is a different term from the readiness "admission classes"
    (``sequences.services.readiness_drift``), which map a reason code to a
    refusal class.
    """

    BACKGROUND = "background", "Background"
    USER_INITIATED = "user_initiated", "User-initiated"


class WorkStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    RELEASED = "released", "Released"
    RUNNING = "running", "Running"
    RETRY_PENDING = "retry_pending", "Retry pending"
    DONE = "done", "Done"
    POISONED = "poisoned", "Poisoned"
    CANCELLED = "cancelled", "Cancelled"
    ARCHIVED = "archived", "Archived"


#: How far ahead of the database clock an outbox row may read and still count
#: as due.
#:
#: ``available_at`` is stamped by the APPLICATION clock when a caller admits
#: work (``enqueue_work`` defaults it from ``timezone.now()``), and every
#: due/claim decision compares it to the DATABASE clock
#: (``statement_timestamp()``). On a cell where Django and PostgreSQL are
#: different hosts those two clocks differ, so a row admitted for "now" can sit
#: a millisecond or more in the database's future.
#:
#: A scheduled lane never notices: it re-examines the row on its next tick,
#: seconds later, by which time the database clock has overtaken the lead.
#: ``release_interactive`` is the one caller that re-checks the row microseconds
#: after writing it, inside the same request, so ANY lead at all refuses it —
#: every interactive run then dies at dispatch with "Aria run could not be
#: released." The allowance makes that comparison meaningful without letting
#: genuinely deferred work through: it is bounded, and a row scheduled further
#: out than this stays refused.
OUTBOX_CLOCK_SKEW_ALLOWANCE_SECONDS = 5

JsonScalar: TypeAlias = None | bool | int | float | str
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TASK_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:-]{0,254}$")


def _required_text(value: object, *, field: str, max_length: int = 255) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field} must not be blank")
    if len(normalized) > max_length:
        raise ValueError(f"{field} must be at most {max_length} characters")
    return normalized


def validate_task_name(value: object) -> str:
    task_name = _required_text(value, field="task_name")
    if not _TASK_NAME_RE.fullmatch(task_name):
        raise ValueError("task_name contains unsupported characters")
    return task_name


def _validate_json_value(value: object, *, path: str = "$") -> None:
    if value is None or isinstance(value, (bool, str, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} must not contain NaN or infinity")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_json_value(item, path=f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{path} contains a non-string object key")
            _validate_json_value(item, path=f"{path}.{key}")
        return
    raise TypeError(f"{path} contains non-JSON value {type(value).__name__}")


def canonical_json(value: object) -> str:
    """Return the one accepted JSON representation for request hashing."""

    _validate_json_value(value)
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def canonical_request_hash(request: object) -> str:
    return hashlib.sha256(canonical_json(request).encode("utf-8")).hexdigest()


def validate_request_hash(value: object) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ValueError("request_hash must be a lowercase 64-character SHA-256 hex digest")
    return value


@dataclass(frozen=True, slots=True)
class UserPrincipal:
    subject: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "subject",
            _required_text(self.subject, field="UserPrincipal.subject"),
        )

    def to_payload(self) -> dict[str, str]:
        return {"kind": "user", "subject": self.subject}


@dataclass(frozen=True, slots=True)
class SystemPrincipal:
    name: str
    grant: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _required_text(self.name, field="SystemPrincipal.name"))
        object.__setattr__(
            self,
            "grant",
            _required_text(self.grant, field="SystemPrincipal.grant"),
        )

    def to_payload(self) -> dict[str, str]:
        return {"kind": "system", "name": self.name, "grant": self.grant}


Principal: TypeAlias = UserPrincipal | SystemPrincipal
AuthorityKind: TypeAlias = Literal["pilot_mandate", "approval_episode"]
EffectAuthorityKind: TypeAlias = Literal[
    "pilot_mandate",
    "approval_episode",
    "engine_stage",
]

AUTHORITY_KINDS = frozenset({"pilot_mandate", "approval_episode"})
EFFECT_AUTHORITY_KINDS = AUTHORITY_KINDS | frozenset({"engine_stage"})


def principal_payload(principal: Principal) -> dict[str, str]:
    if not isinstance(principal, (UserPrincipal, SystemPrincipal)):
        raise TypeError("principal must be a UserPrincipal or SystemPrincipal")
    return principal.to_payload()


def validate_principal_payload(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise TypeError("principal payload must be an object")
    kind = value.get("kind")
    if kind == "user" and set(value) == {"kind", "subject"}:
        return UserPrincipal(subject=value["subject"]).to_payload()
    if kind == "system" and set(value) == {"kind", "name", "grant"}:
        return SystemPrincipal(name=value["name"], grant=value["grant"]).to_payload()
    raise ValueError("principal payload must match UserPrincipal or SystemPrincipal exactly")


def principal_from_payload(value: object) -> Principal:
    normalized = validate_principal_payload(value)
    if normalized["kind"] == "user":
        return UserPrincipal(subject=normalized["subject"])
    return SystemPrincipal(
        name=normalized["name"],
        grant=normalized["grant"],
    )


@dataclass(frozen=True, slots=True)
class AuthorityRef:
    """Immutable reference to policy authority admitted with a capability effect."""

    schema_version: ClassVar[int] = 1

    kind: AuthorityKind
    authority_id: UUID
    authority_version: int

    def __post_init__(self) -> None:
        if self.kind not in AUTHORITY_KINDS:
            raise ValueError(f"unsupported authority kind {self.kind!r}")
        object.__setattr__(self, "authority_id", UUID(str(self.authority_id)))
        if (
            isinstance(self.authority_version, bool)
            or not isinstance(self.authority_version, int)
            or self.authority_version <= 0
        ):
            raise ValueError("AuthorityRef.authority_version must be a positive integer")

    def to_payload(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "kind": self.kind,
            "authority_id": str(self.authority_id),
            "authority_version": self.authority_version,
        }

    @classmethod
    def from_payload(cls, value: Mapping[str, object]) -> "AuthorityRef":
        expected = {
            "schema_version",
            "kind",
            "authority_id",
            "authority_version",
        }
        if not isinstance(value, Mapping) or set(value) != expected:
            raise ValueError(
                "authority ref must contain exactly schema_version, kind, "
                "authority_id, and authority_version"
            )
        if value["schema_version"] != cls.schema_version:
            raise ValueError(f"unsupported authority ref version {value['schema_version']!r}")
        return cls(
            kind=value["kind"],  # type: ignore[arg-type]
            authority_id=value["authority_id"],  # type: ignore[arg-type]
            authority_version=value["authority_version"],  # type: ignore[arg-type]
        )


def validate_authority_ref_payload(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError("authority ref payload must be an object")
    return AuthorityRef.from_payload(value).to_payload()


@dataclass(frozen=True, slots=True)
class BoundEffectAuthority:
    """Immutable authority and admission lineage for one durable effect.

    A minimal :class:`AuthorityRef` is sufficient while synchronously deciding
    whether an action may be admitted. Durable work needs the exact admitted
    action, receipt, request, and budget lineage so the worker can reauthorize
    that same effect rather than merely rechecking a broad mandate.
    """

    schema_version: ClassVar[int] = 2

    kind: AuthorityKind
    authority_id: UUID
    authority_version: int
    action_key: str
    action_version: int
    capability_receipt_id: UUID
    request_hash: str
    budget_reservation_id: UUID | None = None

    def __post_init__(self) -> None:
        reference = AuthorityRef(
            kind=self.kind,
            authority_id=self.authority_id,
            authority_version=self.authority_version,
        )
        object.__setattr__(self, "kind", reference.kind)
        object.__setattr__(self, "authority_id", reference.authority_id)
        object.__setattr__(self, "authority_version", reference.authority_version)
        object.__setattr__(
            self,
            "action_key",
            _required_text(self.action_key, field="BoundEffectAuthority.action_key"),
        )
        if (
            isinstance(self.action_version, bool)
            or not isinstance(self.action_version, int)
            or self.action_version <= 0
        ):
            raise ValueError("BoundEffectAuthority.action_version must be a positive integer")
        object.__setattr__(
            self,
            "capability_receipt_id",
            UUID(str(self.capability_receipt_id)),
        )
        object.__setattr__(self, "request_hash", validate_request_hash(self.request_hash))
        if self.budget_reservation_id is not None:
            object.__setattr__(
                self,
                "budget_reservation_id",
                UUID(str(self.budget_reservation_id)),
            )
        if self.kind == "pilot_mandate" and self.budget_reservation_id is None:
            raise ValueError("pilot_mandate bound effects require a budget_reservation_id")
        # Approval episodes may resolve a pilot checkpoint. In that case the
        # policy owner requires and verifies the reservation; standalone
        # approvals legitimately carry no pilot budget lineage.

    @property
    def authority_ref(self) -> AuthorityRef:
        return AuthorityRef(
            kind=self.kind,
            authority_id=self.authority_id,
            authority_version=self.authority_version,
        )

    def to_payload(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "kind": self.kind,
            "authority_id": str(self.authority_id),
            "authority_version": self.authority_version,
            "action_key": self.action_key,
            "action_version": self.action_version,
            "capability_receipt_id": str(self.capability_receipt_id),
            "request_hash": self.request_hash,
            "budget_reservation_id": (
                str(self.budget_reservation_id) if self.budget_reservation_id is not None else None
            ),
        }

    @classmethod
    def from_payload(cls, value: Mapping[str, object]) -> "BoundEffectAuthority":
        expected = {
            "schema_version",
            "kind",
            "authority_id",
            "authority_version",
            "action_key",
            "action_version",
            "capability_receipt_id",
            "request_hash",
            "budget_reservation_id",
        }
        if not isinstance(value, Mapping) or set(value) != expected:
            raise ValueError(
                "bound effect authority must contain exactly schema_version, kind, "
                "authority_id, authority_version, action_key, action_version, "
                "capability_receipt_id, request_hash, and budget_reservation_id"
            )
        if value["schema_version"] != cls.schema_version:
            raise ValueError(
                f"unsupported bound effect authority version {value['schema_version']!r}"
            )
        return cls(
            kind=value["kind"],  # type: ignore[arg-type]
            authority_id=value["authority_id"],  # type: ignore[arg-type]
            authority_version=value["authority_version"],  # type: ignore[arg-type]
            action_key=value["action_key"],  # type: ignore[arg-type]
            action_version=value["action_version"],  # type: ignore[arg-type]
            capability_receipt_id=value["capability_receipt_id"],  # type: ignore[arg-type]
            request_hash=value["request_hash"],  # type: ignore[arg-type]
            budget_reservation_id=value["budget_reservation_id"],  # type: ignore[arg-type]
        )


def validate_bound_effect_authority_payload(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError("bound effect authority payload must be an object")
    if value.get("kind") == "engine_stage":
        return EngineStageBoundEffectAuthority.from_payload(value).to_payload()
    return BoundEffectAuthority.from_payload(value).to_payload()


@dataclass(frozen=True, slots=True)
class EngineStageBoundEffectAuthority:
    """Immutable admission lineage for one asynchronous engine stage."""

    schema_version: ClassVar[int] = 1
    kind: ClassVar[Literal["engine_stage"]] = "engine_stage"

    engine_run_id: UUID
    engine_step_id: UUID
    policy_decision_id: UUID
    capacity_decision_id: UUID
    request_hash: str
    usage_reservation_id: UUID | None = None

    def __post_init__(self) -> None:
        for field_name in (
            "engine_run_id",
            "engine_step_id",
            "policy_decision_id",
            "capacity_decision_id",
        ):
            object.__setattr__(self, field_name, UUID(str(getattr(self, field_name))))
        object.__setattr__(self, "request_hash", validate_request_hash(self.request_hash))
        if self.usage_reservation_id is not None:
            object.__setattr__(
                self,
                "usage_reservation_id",
                UUID(str(self.usage_reservation_id)),
            )

    def to_payload(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "kind": self.kind,
            "engine_run_id": str(self.engine_run_id),
            "engine_step_id": str(self.engine_step_id),
            "policy_decision_id": str(self.policy_decision_id),
            "capacity_decision_id": str(self.capacity_decision_id),
            "request_hash": self.request_hash,
            "usage_reservation_id": (
                str(self.usage_reservation_id) if self.usage_reservation_id is not None else None
            ),
        }

    @classmethod
    def from_payload(
        cls,
        value: Mapping[str, object],
    ) -> "EngineStageBoundEffectAuthority":
        expected = {
            "schema_version",
            "kind",
            "engine_run_id",
            "engine_step_id",
            "policy_decision_id",
            "capacity_decision_id",
            "request_hash",
            "usage_reservation_id",
        }
        if not isinstance(value, Mapping) or set(value) != expected:
            raise ValueError(
                "engine stage authority must contain exactly schema_version, kind, "
                "engine_run_id, engine_step_id, policy_decision_id, "
                "capacity_decision_id, request_hash, and usage_reservation_id"
            )
        if value["schema_version"] != cls.schema_version:
            raise ValueError(
                f"unsupported engine stage authority version {value['schema_version']!r}"
            )
        if value["kind"] != cls.kind:
            raise ValueError(f"unsupported engine stage authority kind {value['kind']!r}")
        return cls(
            engine_run_id=value["engine_run_id"],  # type: ignore[arg-type]
            engine_step_id=value["engine_step_id"],  # type: ignore[arg-type]
            policy_decision_id=value["policy_decision_id"],  # type: ignore[arg-type]
            capacity_decision_id=value["capacity_decision_id"],  # type: ignore[arg-type]
            request_hash=value["request_hash"],  # type: ignore[arg-type]
            usage_reservation_id=value["usage_reservation_id"],  # type: ignore[arg-type]
        )


BoundEffectAuthorityContract: TypeAlias = BoundEffectAuthority | EngineStageBoundEffectAuthority


@dataclass(frozen=True, slots=True)
class CallContext:
    """Trusted organization and principal context shared by sync and async work.

    Request payloads are deliberately absent.  HTTP and worker trust boundaries
    construct this value from authenticated/runtime state; domain objects and
    model-authored arguments may not reconstruct authority.
    """

    schema_version: ClassVar[int] = 2

    org_id: UUID
    principal: Principal
    authority_ref: AuthorityRef | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "org_id", UUID(str(self.org_id)))
        principal_payload(self.principal)
        if self.authority_ref is not None and not isinstance(self.authority_ref, AuthorityRef):
            raise TypeError("CallContext.authority_ref must be an AuthorityRef or None")

    def to_payload(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "org_id": str(self.org_id),
            "principal": principal_payload(self.principal),
            "authority_ref": (
                self.authority_ref.to_payload() if self.authority_ref is not None else None
            ),
        }

    @classmethod
    def from_payload(cls, value: Mapping[str, object]) -> "CallContext":
        if not isinstance(value, Mapping):
            raise ValueError("call context must be an object")
        version = value.get("schema_version")
        legacy_expected = {"schema_version", "org_id", "principal"}
        current_expected = {*legacy_expected, "authority_ref"}
        if version == 1 and set(value) == legacy_expected:
            authority_ref = None
        elif version == cls.schema_version and set(value) == current_expected:
            raw_authority_ref = value["authority_ref"]
            authority_ref = (
                None
                if raw_authority_ref is None
                else AuthorityRef.from_payload(raw_authority_ref)  # type: ignore[arg-type]
            )
        else:
            raise ValueError("call context must match the versioned schema exactly")
        return cls(
            org_id=value["org_id"],  # type: ignore[arg-type]
            principal=principal_from_payload(value["principal"]),
            authority_ref=authority_ref,
        )


@dataclass(frozen=True, slots=True)
class PreEffectAuthorityContext:
    """Trusted pre-effect callback input reconstructed from admitted outbox data."""

    org_id: UUID
    principal: Principal
    authority_ref: AuthorityRef
    action_key: str
    action_version: int
    capability_receipt_id: UUID
    request_hash: str
    budget_reservation_id: UUID | None

    @classmethod
    def from_bound_authority(
        cls,
        *,
        org_id: object,
        principal: Principal,
        authority: BoundEffectAuthority,
    ) -> "PreEffectAuthorityContext":
        return cls(
            org_id=UUID(str(org_id)),
            principal=principal,
            authority_ref=authority.authority_ref,
            action_key=authority.action_key,
            action_version=authority.action_version,
            capability_receipt_id=authority.capability_receipt_id,
            request_hash=authority.request_hash,
            budget_reservation_id=authority.budget_reservation_id,
        )


@dataclass(frozen=True, slots=True)
class EngineStagePreEffectAuthorityContext:
    """Trusted pre-effect input reconstructed from engine-stage admission."""

    org_id: UUID
    principal: Principal
    engine_run_id: UUID
    engine_step_id: UUID
    policy_decision_id: UUID
    capacity_decision_id: UUID
    request_hash: str
    usage_reservation_id: UUID | None
    kind: ClassVar[Literal["engine_stage"]] = "engine_stage"

    @classmethod
    def from_bound_authority(
        cls,
        *,
        org_id: object,
        principal: Principal,
        authority: EngineStageBoundEffectAuthority,
    ) -> "EngineStagePreEffectAuthorityContext":
        return cls(
            org_id=UUID(str(org_id)),
            principal=principal,
            engine_run_id=authority.engine_run_id,
            engine_step_id=authority.engine_step_id,
            policy_decision_id=authority.policy_decision_id,
            capacity_decision_id=authority.capacity_decision_id,
            request_hash=authority.request_hash,
            usage_reservation_id=authority.usage_reservation_id,
        )


PreEffectAuthorityContextContract: TypeAlias = (
    PreEffectAuthorityContext | EngineStagePreEffectAuthorityContext
)


@dataclass(frozen=True, slots=True)
class SlimTicket:
    """The complete broker contract; durable args remain in TaskOutbox."""

    schema_version: ClassVar[int] = 1

    task_name: str
    org_id: UUID
    outbox_ref: UUID

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_name", validate_task_name(self.task_name))
        object.__setattr__(self, "org_id", UUID(str(self.org_id)))
        object.__setattr__(self, "outbox_ref", UUID(str(self.outbox_ref)))

    def to_payload(self) -> dict[str, str]:
        return {
            "task_name": self.task_name,
            "org_id": str(self.org_id),
            "outbox_ref": str(self.outbox_ref),
        }

    @classmethod
    def from_payload(cls, value: Mapping[str, object]) -> "SlimTicket":
        expected = {"task_name", "org_id", "outbox_ref"}
        if not isinstance(value, Mapping) or set(value) != expected:
            raise ValueError("slim ticket must contain exactly task_name, org_id, and outbox_ref")
        return cls(
            task_name=value["task_name"],
            org_id=value["org_id"],
            outbox_ref=value["outbox_ref"],
        )


#: Fields the D22 tenant-DB routing reference is allowed to carry — the
#: non-secret shape the control-plane ``/connection`` payload exposes plus the
#: two wire-envelope fields (``schema_version`` and the non-secret
#: ``organization_id`` the worker cross-checks against the ticket). The primary
#: security property is THIS allowlist: any key outside the set is refused (see
#: ``_reject_credential_keys``). None of the allowed field names are scanned for
#: credential substrings, so the legitimate ``*secret*``/``*key*`` fields cannot
#: self-trip the guard.
_TENANT_DB_REFERENCE_ALLOWED_FIELDS = frozenset(
    {
        "schema_version",
        "organization_id",
        "subdomain",
        "database_secret_arn",
        "customer_managed_key_arn",
        "customer_managed_key_revoked",
        "serves_tier1_shard",
    }
)

#: Substrings that make a rejected *unexpected* key's error message name why it
#: was refused (a resolved password/DSN/connection-string must never ride the
#: broker). NOTE: this scan is diagnostic only — the allowlist above is the
#: actual defence. Any key outside the allowlist is refused regardless of
#: whether it matches a substring here; this list only improves the message.
_TENANT_DB_REFERENCE_CREDENTIAL_SUBSTRINGS = (
    "password",
    "passwd",
    "secret",
    "dsn",
    "connection_string",
    "connection-string",
    "url",
    "token",
    "credential",
    "key",
)


@dataclass(frozen=True, slots=True)
class TenantDbReference:
    """Non-secret tenant-DB routing reference stamped on a migrated envelope (D22 WS-A).

    Mirrors the control-plane ``/connection`` payload the connection manager
    already consumes (:mod:`tenancy.connection_manager`): ``subdomain`` +
    ``database_secret_arn`` + the CMK fields, plus the non-secret
    ``organization_id`` the worker cross-checks against the ticket's org (so a
    swapped/forged reference cannot bind another tenant's database) and a
    ``schema_version`` so an older worker rejects a future shape with a clear
    version error rather than an opaque "unexpected field". The worker resolves
    the real credential from ``database_secret_arn`` through the CM seam at
    execution time, so the resolved secret never rides the broker. A
    credential-bearing key is refused at construction from a payload/header so a
    live password/DSN can never be smuggled onto the wire.

    NOTE (rolling deploy): ``from_payload`` refuses any unexpected key, so
    adding a field is a breaking wire change — a producer stamping a new field
    poisons an older worker. Bump ``schema_version`` and roll workers before
    producers. Safe today only because the D22 bind flag is DORMANT, so no
    reference rides the broker yet. That note governed the v2 bump below: the
    version rose from 1 to 2 when ``serves_tier1_shard`` joined (honor-the-ARN,
    campaign multi-org-tier2, coordinator security review finding 1), with
    ZERO references on the wire to poison any worker.

    ``serves_tier1_shard`` carries the RESIDENCY the producer resolved: the
    producer knows a SHARED binding that carries
    an alias is shard-resident, and the worker's registration path
    (tenancy.connection_manager.ensure_tenant_alias_from_reference) reads this
    fact so the alias is registered SHARED_SHARD-labeled and the cross-tier
    guard runs — instead of the DEDICATED default that previously made
    warm-up order decide whether a shard tenant's identity was ever checked.
    It is a non-secret routing fact: it names which KIND of database the
    reference reaches, never a credential.
    """

    schema_version: ClassVar[int] = 2

    organization_id: UUID
    subdomain: str
    database_secret_arn: str
    customer_managed_key_arn: str | None = None
    customer_managed_key_revoked: bool = False
    serves_tier1_shard: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "organization_id", UUID(str(self.organization_id)))
        object.__setattr__(
            self,
            "subdomain",
            _required_text(self.subdomain, field="TenantDbReference.subdomain"),
        )
        object.__setattr__(
            self,
            "database_secret_arn",
            _required_text(
                self.database_secret_arn,
                field="TenantDbReference.database_secret_arn",
                max_length=2048,
            ),
        )
        if self.customer_managed_key_arn is not None:
            object.__setattr__(
                self,
                "customer_managed_key_arn",
                _required_text(
                    self.customer_managed_key_arn,
                    field="TenantDbReference.customer_managed_key_arn",
                    max_length=2048,
                ),
            )
        if not isinstance(self.customer_managed_key_revoked, bool):
            raise TypeError("TenantDbReference.customer_managed_key_revoked must be a bool")
        if not isinstance(self.serves_tier1_shard, bool):
            raise TypeError("TenantDbReference.serves_tier1_shard must be a bool")

    def to_payload(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "organization_id": str(self.organization_id),
            "subdomain": self.subdomain,
            "database_secret_arn": self.database_secret_arn,
            "customer_managed_key_arn": self.customer_managed_key_arn,
            "customer_managed_key_revoked": self.customer_managed_key_revoked,
            "serves_tier1_shard": self.serves_tier1_shard,
        }

    @staticmethod
    def _reject_credential_keys(keys) -> None:
        for key in keys:
            if key in _TENANT_DB_REFERENCE_ALLOWED_FIELDS:
                continue
            lowered = str(key).lower()
            if any(sub in lowered for sub in _TENANT_DB_REFERENCE_CREDENTIAL_SUBSTRINGS):
                raise ValueError(
                    f"TenantDbReference refuses credential-bearing field {key!r}; only "
                    "non-secret routing fields may travel on the broker"
                )
            raise ValueError(f"TenantDbReference received unexpected field {key!r}")

    @classmethod
    def from_payload(cls, value: Mapping[str, object]) -> "TenantDbReference":
        if not isinstance(value, Mapping):
            raise TypeError("tenant DB reference payload must be an object")
        # Version-gate BEFORE the credential/allowlist scan so a future shape
        # (a higher schema_version carrying a new field) fails an older worker
        # with a clear "unsupported version", not an opaque "unexpected field".
        #
        # AN ABSENT VERSION IS REFUSED TOO (automated security review round 2,
        # finding 1, 2026-10-26): only a MISMATCH refused, so an unversioned
        # payload rode the fail-open default for ``serves_tier1_shard`` --
        # False, DEDICATED -- which is the label that decides whether the
        # connection manager's cross-tier guard runs. ``to_payload`` always
        # writes the version, so an unversioned payload is a shape no
        # producer emits; the wire parse refuses it rather than guess its era.
        version = value.get("schema_version")
        if version is None:
            raise ValueError(
                "tenant DB reference payload carries no schema_version; an "
                "unversioned payload is not a shape any producer writes (fail closed)"
            )
        if version != cls.schema_version:
            raise ValueError(f"unsupported tenant DB reference version {version!r}")
        cls._reject_credential_keys(value.keys())
        missing = {"organization_id", "subdomain", "database_secret_arn"} - set(value)
        if missing:
            raise ValueError(
                f"tenant DB reference is missing required field(s): {sorted(missing)}"
            )
        return cls(
            organization_id=value["organization_id"],  # type: ignore[arg-type]
            subdomain=value["subdomain"],  # type: ignore[arg-type]
            database_secret_arn=value["database_secret_arn"],  # type: ignore[arg-type]
            customer_managed_key_arn=value.get("customer_managed_key_arn"),  # type: ignore[arg-type]
            customer_managed_key_revoked=bool(value.get("customer_managed_key_revoked", False)),
            serves_tier1_shard=bool(value.get("serves_tier1_shard", False)),
        )

    def to_header_value(self) -> str:
        """JSON-safe, canonical single-string form for a broker header/attribute."""

        return canonical_json(self.to_payload())

    @classmethod
    def from_header_value(cls, value: object) -> "TenantDbReference":
        if not isinstance(value, str) or not value.strip():
            raise ValueError("tenant DB reference header must be a non-empty JSON string")
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("tenant DB reference header is not valid JSON") from exc
        return cls.from_payload(decoded)


#: Wire-level sentinel only — never a real org, never a pseudo-tenant row.
#: Used solely as ``SlimTicket.org_id`` / the SQS ``MessageGroupId`` for
#: GLOBAL-scoped tickets released by :mod:`task_outbox.global_ops` (D25 A9
#: S1). A fixed, clearly-non-nil UUID so it can never collide with a real
#: organization id.
GLOBAL_WORK_ORGANIZATION_ID = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")

#: The literal ``ReadyEnvelope.organization_id``/``GlobalOpsWork`` scope value
#: for GLOBAL-scoped work (A6.3) — distinct from
#: :data:`GLOBAL_WORK_ORGANIZATION_ID`, which is a UUID wire sentinel for a
#: different layer (``SlimTicket.org_id``/SQS ``MessageGroupId``). This one is
#: deliberately a non-UUID string so ``ReadyEnvelope`` can tell "no real
#: tenant" apart from "malformed UUID" before ever attempting to parse one.
GLOBAL_ORGANIZATION_SCOPE = "GLOBAL"


@dataclass(frozen=True, slots=True)
class ReadyEnvelope:
    """The ready_queue admission trigger (D25 A8/A9); mirrors SlimTicket's shape.

    Published by task-dispatcher, consumed by task-publisher -- the shared
    wire contract pinned across both builds (docs/architecture/log.md's
    2026-07-24 interface decision). ``organization_id`` is either the literal
    string ``"GLOBAL"`` (:data:`GLOBAL_ORGANIZATION_SCOPE`, system-scoped
    work, A6.3) or a tenant UUID string. Unlike :class:`SlimTicket`, it is
    deliberately NOT cast to :class:`UUID` so ``"GLOBAL"`` remains a valid,
    non-UUID value — callers classify scope with a literal string check
    before ever attempting UUID parsing. The interactive lane is rejected:
    interactive work bypasses ready envelopes entirely via direct-publish-on-
    commit (``task_outbox.envelope.release_interactive``), so an envelope
    naming that lane can only be a caller bug.
    """

    schema_version: ClassVar[int] = 1

    organization_id: str
    lane: WorkLane

    def __post_init__(self) -> None:
        if isinstance(self.organization_id, UUID):
            # Real callers construct this directly from a Django ``.pk``
            # (fanout.py's immediate-publish path, dispatcher.py's backstop
            # scan) -- both pass a UUID instance, never a pre-stringified
            # one. Coerce before the GLOBAL-literal/text checks below rather
            # than rejecting a perfectly valid tenant id.
            normalized = str(self.organization_id)
        else:
            normalized = _required_text(self.organization_id, field="ReadyEnvelope.organization_id")
        if normalized != GLOBAL_ORGANIZATION_SCOPE:
            try:
                UUID(normalized)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "ReadyEnvelope.organization_id must be the literal 'GLOBAL' " "or a UUID string"
                ) from exc
        object.__setattr__(self, "organization_id", normalized)
        try:
            normalized_lane = WorkLane(self.lane)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"unsupported work lane: {self.lane!r}") from exc
        if normalized_lane == WorkLane.INTERACTIVE:
            raise ValueError(
                "interactive lane bypasses ready envelopes via direct-publish-on-commit"
            )
        object.__setattr__(self, "lane", normalized_lane)

    def to_payload(self) -> dict[str, str]:
        return {
            "organization_id": self.organization_id,
            "lane": self.lane.value,
        }

    @classmethod
    def from_payload(cls, value: Mapping[str, object]) -> "ReadyEnvelope":
        expected = {"organization_id", "lane"}
        if not isinstance(value, Mapping) or set(value) != expected:
            raise ValueError("ready envelope must contain exactly organization_id and lane")
        return cls(
            organization_id=value["organization_id"],  # type: ignore[arg-type]
            lane=value["lane"],  # type: ignore[arg-type]
        )


@dataclass(frozen=True, slots=True)
class ClaimedWork:
    outbox_ref: UUID
    org_id: UUID
    task_name: str
    lane: str
    payload: Mapping[str, Any]
    principal: Mapping[str, Any]
    request_hash: str
    attempt_count: int
    lease_expires_at: datetime
    started_at: datetime
    authority_ref: Mapping[str, Any] | None = None
