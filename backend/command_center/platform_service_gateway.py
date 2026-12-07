"""Registry-driven invocation boundary for versioned platform services.

The architecture registry is the only service/interface catalog. Providers
register executable handlers outward; consumers never import provider modules
or trust model-authored tenant, actor, permission, or consumer context.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Iterator, Mapping, Protocol

from jsonschema import ValidationError
from jsonschema.validators import validator_for
from referencing import Registry, Resource

from .contracts import PlatformServiceInterfaceContract
from .registry import get_architecture

# Platform-service schemas live inside the packages that author them, so this
# anchor must be the backend package root and nothing above it. `parents[2]` was
# the repository root in a checkout and `/` in the published image, where the
# build context is ./backend and nothing above /app exists -- so every schema
# read resolved locally and failed in the image.
BACKEND_ROOT = Path(__file__).resolve().parents[1]
MAX_DISCOVERY_PAGE_SIZE = 100
DEFAULT_DISCOVERY_PAGE_SIZE = 25
_TRUSTED_CONTEXT_MARKER = object()


class PlatformServiceGatewayError(ValueError):
    """Base error for fail-closed platform-service gateway failures."""


class PlatformServiceAccessDenied(PermissionError, PlatformServiceGatewayError):
    """Trusted context or consumer authorization is missing."""


class PlatformServiceNotAvailable(LookupError, PlatformServiceGatewayError):
    """The requested interface, operation, version, schema, or handler is absent."""


class PlatformServiceSchemaError(PlatformServiceGatewayError):
    """A request or result failed its canonical closed schema."""


class PlatformServiceHandlerConflict(PlatformServiceGatewayError):
    """Two different handlers attempted to own one exact operation."""


@dataclass(frozen=True, slots=True)
class PlatformServiceInvocationContext:
    """Server-issued context passed to platform-service handlers."""

    organization: Any
    actor: Any
    consumer_surface: str
    purpose: str
    request_id: str
    permission_scope: tuple[str, ...]
    intent: str = ""
    context_profile_key: str = ""
    context_profile_revision: int | None = None
    context_binding: Mapping[str, Any] = field(default_factory=dict)
    budgets: Mapping[str, Any] = field(default_factory=dict)
    _marker: object = field(default=None, repr=False, compare=False)

    @classmethod
    def from_authenticated_runtime(
        cls,
        *,
        organization: Any,
        actor: Any,
        consumer_surface: str,
        purpose: str,
        request_id: str,
        permission_scope: tuple[str, ...] | list[str],
        intent: str = "",
        context_profile_key: str = "",
        context_profile_revision: int | None = None,
        context_binding: Mapping[str, Any] | None = None,
        budgets: Mapping[str, Any] | None = None,
    ) -> "PlatformServiceInvocationContext":
        organization_id = getattr(organization, "id", None)
        actor_id = getattr(actor, "pk", None) or getattr(actor, "id", None)
        consumer = str(consumer_surface or "").strip()
        normalized_purpose = str(purpose or "").strip()
        normalized_request_id = str(request_id or "").strip()
        permissions = tuple(
            sorted({str(value).strip() for value in permission_scope if str(value).strip()})
        )
        if (
            organization_id is None
            or actor_id is None
            or not consumer
            or not normalized_purpose
            or not normalized_request_id
            or not permissions
        ):
            raise PlatformServiceAccessDenied(
                "authenticated organization, actor, consumer, purpose, request, "
                "and permission scope are required"
            )
        if context_profile_revision is not None and (
            isinstance(context_profile_revision, bool)
            or not isinstance(context_profile_revision, int)
            or context_profile_revision < 1
        ):
            raise PlatformServiceAccessDenied("context profile revision must be a positive integer")
        return cls(
            organization=organization,
            actor=actor,
            consumer_surface=consumer,
            purpose=normalized_purpose,
            request_id=normalized_request_id,
            permission_scope=permissions,
            intent=str(intent or "").strip(),
            context_profile_key=str(context_profile_key or "").strip(),
            context_profile_revision=context_profile_revision,
            context_binding=dict(context_binding or {}),
            budgets=dict(budgets or {}),
            _marker=_TRUSTED_CONTEXT_MARKER,
        )


class PlatformServiceHandler(Protocol):
    def __call__(
        self,
        context: PlatformServiceInvocationContext,
        request: Mapping[str, Any],
    ) -> Mapping[str, Any]: ...


@dataclass(frozen=True, slots=True)
class PlatformServiceInvocationOutcome:
    interface_identity: str
    version: str
    operation: str
    request_hash: str
    result_hash: str
    receipt_ref: str
    result: Mapping[str, Any]

    def to_payload(self) -> dict[str, Any]:
        return {
            "interface_identity": self.interface_identity,
            "version": self.version,
            "operation": self.operation,
            "request_hash": self.request_hash,
            "result_hash": self.result_hash,
            "receipt_ref": self.receipt_ref,
            "result": dict(self.result),
        }


_HANDLERS: dict[tuple[str, str, str], PlatformServiceHandler] = {}
_HANDLER_LOCK = RLock()


def _canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise PlatformServiceSchemaError("platform-service payload must be canonical JSON") from exc


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value)).hexdigest()


def _trusted(context: PlatformServiceInvocationContext) -> None:
    if (
        not isinstance(context, PlatformServiceInvocationContext)
        or context._marker is not _TRUSTED_CONTEXT_MARKER
    ):
        raise PlatformServiceAccessDenied("server-issued platform-service context is required")


def _interface_rows() -> tuple[tuple[str, PlatformServiceInterfaceContract], ...]:
    rows: list[tuple[str, PlatformServiceInterfaceContract]] = []
    for service_key, service in get_architecture().platform_services.items():
        for interface in service.interfaces:
            rows.append((f"{service_key}.{interface.key}", interface))
    return tuple(sorted(rows, key=lambda row: (row[0], row[1].version)))


def resolve_platform_service_interface(
    interface_identity: str,
    version: str,
) -> PlatformServiceInterfaceContract:
    identity = str(interface_identity or "").strip()
    exact_version = str(version or "").strip()
    matches = [
        interface
        for candidate_identity, interface in _interface_rows()
        if candidate_identity == identity and interface.version == exact_version
    ]
    if len(matches) != 1:
        raise PlatformServiceNotAvailable(
            "platform-service interface or exact version is not available"
        )
    return matches[0]


def register_platform_service_handler(
    interface_identity: str,
    version: str,
    operation: str,
    handler: PlatformServiceHandler,
) -> None:
    """Register one provider handler against an exact canonical operation."""

    interface = resolve_platform_service_interface(interface_identity, version)
    normalized_operation = str(operation or "").strip()
    if normalized_operation not in interface.operations:
        raise PlatformServiceNotAvailable(
            "platform-service operation is not declared by the canonical interface"
        )
    if not callable(handler):
        raise TypeError("platform-service handler must be callable")
    key = (str(interface_identity).strip(), interface.version, normalized_operation)
    with _HANDLER_LOCK:
        previous = _HANDLERS.get(key)
        if previous is not None and previous is not handler:
            raise PlatformServiceHandlerConflict(
                "platform-service operation already has a different handler"
            )
        _HANDLERS[key] = handler


def clear_platform_service_handlers_for_tests() -> None:
    """Clear process-local handler registrations in isolated tests only."""

    with _HANDLER_LOCK:
        _HANDLERS.clear()


@contextmanager
def isolated_platform_service_handlers_for_tests() -> Iterator[None]:
    """Clear the handler registry for the block, then RESTORE it on exit.

    ``clear_platform_service_handlers_for_tests`` is destructive and one-way, and
    ``_HANDLERS`` is PROCESS state rather than module state. A test module that
    clears it around each of its own tests is therefore correct inside that
    module and wrong across modules: nothing rebuilds the registry, so every test
    collected afterwards in the same pytest process resolves no handler at all
    and fails with ``PlatformServiceNotAvailable`` for an operation that is
    registered perfectly well.

    That is how a whole shard went red. ``dev_harness.backend_test_shard`` keeps
    ``command_center/tests`` whole and places it first, and one shard also
    collects ``tests/test_ai_value_add_generation.py``; the later module then
    reads an empty registry and reports a missing handler for
    ``organization_knowledge.knowledge.operational-context@v1:prepare_context``.

    Snapshot-and-restore rather than re-register: restoring the exact prior
    mapping cannot promote a handler a test registered only for itself, and it
    does not depend on which providers happen to be installed.
    """

    with _HANDLER_LOCK:
        snapshot = dict(_HANDLERS)
    clear_platform_service_handlers_for_tests()
    clear_platform_service_schema_cache_for_tests()
    try:
        yield
    finally:
        with _HANDLER_LOCK:
            _HANDLERS.clear()
            _HANDLERS.update(snapshot)
        clear_platform_service_schema_cache_for_tests()


def platform_service_handler_parity_issues(
    *,
    model_visible_only: bool = False,
) -> tuple[str, ...]:
    expected: set[tuple[str, str, str]] = set()
    for identity, interface in _interface_rows():
        operations = (
            interface.model_visible_operations if model_visible_only else interface.operations
        )
        expected.update((identity, interface.version, operation) for operation in operations)
    with _HANDLER_LOCK:
        actual = set(_HANDLERS)
    missing = sorted(expected - actual)
    conflicts = sorted(
        actual
        - {
            (identity, interface.version, operation)
            for identity, interface in _interface_rows()
            for operation in interface.operations
        }
    )
    return tuple(
        [
            f"missing platform-service handler: {identity}@{version}:{operation}"
            for identity, version, operation in missing
        ]
        + [
            f"unregistered platform-service handler: {identity}@{version}:{operation}"
            for identity, version, operation in conflicts
        ]
    )


def _authorize_interface(
    context: PlatformServiceInvocationContext,
    interface: PlatformServiceInterfaceContract,
    *,
    operation: str | None = None,
    model_visible: bool,
) -> None:
    _trusted(context)
    if context.consumer_surface not in interface.consumer_surfaces:
        raise PlatformServiceAccessDenied(
            "consumer surface is not authorized for this platform-service interface"
        )
    if operation is None:
        return
    if operation not in interface.operations:
        raise PlatformServiceNotAvailable("platform-service operation is not available")
    if model_visible and operation not in interface.model_visible_operations:
        raise PlatformServiceAccessDenied("platform-service operation is not model-visible")


def _json_pointer(document: Mapping[str, Any], pointer: str) -> Any:
    current: Any = document
    for raw_part in pointer.removeprefix("/").split("/") if pointer else ():
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, Mapping) or part not in current:
            raise PlatformServiceNotAvailable("platform-service schema fragment is unavailable")
        current = current[part]
    return current


def _resolved_schema_path(reference: str) -> Path:
    """Resolve a package-relative schema reference and prove it stays inside backend/.

    Both call sites go through here. `_schema_document` had a containment check
    and `_schema_registry` had none, so extracting this does not merely stop the
    two from drifting -- it adds containment to a site that lacked it entirely,
    against an anchor that is strictly tighter than the old repository root.

    The resolved path must be a PROPER descendant of BACKEND_ROOT, not merely
    contained by it. Equality is the one case where `.parent` breaks the
    invariant: `"."` is neither empty nor absolute and has no `..` component, so
    it passes the shape check, resolves to BACKEND_ROOT itself, and satisfies
    `relative_to` trivially -- after which `_schema_registry` would glob one
    level ABOVE the backend package (the repository root in a checkout, `/` in
    the image). Requiring a proper descendant is what actually makes the
    docstring's promise true: callers may take `.parent` of the returned file
    path and stay inside the package.
    """
    path_value, _, _fragment = str(reference or "").partition("#")
    if not path_value or path_value.startswith("/") or ".." in Path(path_value).parts:
        raise PlatformServiceNotAvailable(
            "platform-service schema reference must be a relative path inside the backend package"
        )
    anchor = BACKEND_ROOT.resolve()
    try:
        candidate = (BACKEND_ROOT / path_value).resolve()
    except ValueError as exc:
        # An embedded NUL byte survives Path() construction and .parts, and only
        # raises a bare ValueError here, at the syscall. Convert it rather than
        # letting an undeclared exception type escape the gateway.
        raise PlatformServiceNotAvailable(
            "platform-service schema reference is not a usable path"
        ) from exc
    if candidate == anchor:
        raise PlatformServiceNotAvailable(
            "platform-service schema reference must name a file inside the backend "
            "package, not the package root"
        )
    try:
        candidate.relative_to(anchor)
    except ValueError as exc:
        raise PlatformServiceNotAvailable(
            "platform-service schema path is outside the backend package"
        ) from exc
    return candidate


# Per-process schema caches. Platform-service schemas are immutable package data
# in the image, so every governed call used to pay a file read, a JSON parse, a
# `check_schema` pass, a directory glob with a second parse of every sibling, and
# a validator build -- per request and again per result. The caches below hold
# only those derived artifacts. Rules:
#
# * Every key is a resolved absolute `Path` from `_resolved_schema_path`, which
#   runs its containment check on EVERY call before any lookup. A raw reference
#   string is never a key, so a monkeypatched `BACKEND_ROOT` cannot hit an entry
#   that was built for a different root.
# * `validate(value)` is never cached. It runs for every request and every result.
# * `lru_cache` never stores a raised exception. In addition, every schema
#   failure clears all caches before it raises, so a repaired file is read again
#   on the next call and no failure state survives. The worst case under a broken
#   schema is the uncached per-call cost that existed before these caches.
# * Cached documents are shared between callers. Nothing that leaves this module
#   may alias them: `describe_platform_service_interface` returns deep copies.
_SCHEMA_FILE_CACHE_SIZE = 256
_SCHEMA_DIRECTORY_CACHE_SIZE = 64
_SCHEMA_VALIDATOR_CACHE_SIZE = 256


@lru_cache(maxsize=_SCHEMA_FILE_CACHE_SIZE)
def _parsed_schema_file(path: Path) -> Any:
    """Read and parse one schema file once per process; raw errors propagate."""

    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=_SCHEMA_DIRECTORY_CACHE_SIZE)
def _schema_registry(directory: Path) -> Registry:
    registry = Registry()
    for candidate in sorted(directory.glob("*.schema.json")):
        try:
            document = _parsed_schema_file(candidate)
            resource = Resource.from_contents(document)
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            continue
        identifier = str(document.get("$id") or candidate.as_uri()).strip()
        registry = registry.with_resource(identifier, resource)
        registry = registry.with_resource(candidate.as_uri(), resource)
    return registry


@lru_cache(maxsize=_SCHEMA_FILE_CACHE_SIZE)
def _checked_validator_type(path: Path) -> type:
    """Return the validator class for one document after its `check_schema` pass."""

    document = _parsed_schema_file(path)
    validator_type = validator_for(document)
    validator_type.check_schema(document)
    return validator_type


@lru_cache(maxsize=_SCHEMA_VALIDATOR_CACHE_SIZE)
def _compiled_schema_validator(path: Path, fragment: str) -> Any:
    document = _parsed_schema_file(path)
    schema = _json_pointer(document, fragment.removeprefix("/"))
    return _checked_validator_type(path)(
        document,
        registry=_schema_registry(path.parent),
    ).evolve(schema=schema)


def _clear_schema_caches() -> None:
    _compiled_schema_validator.cache_clear()
    _checked_validator_type.cache_clear()
    _schema_registry.cache_clear()
    _parsed_schema_file.cache_clear()


def clear_platform_service_schema_cache_for_tests() -> None:
    """Drop every process-local schema cache in isolated tests only."""

    _clear_schema_caches()


def _schema_unavailable(message: str) -> PlatformServiceNotAvailable:
    _clear_schema_caches()
    return PlatformServiceNotAvailable(message)


def _schema_location(reference: str) -> tuple[Path, str]:
    _path_value, _, fragment = str(reference or "").partition("#")
    return _resolved_schema_path(reference), fragment


def _schema_document(
    reference: str, *, label: str = ""
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Return the SHARED cached document and fragment; callers must not mutate."""

    candidate, fragment = _schema_location(reference)
    return _schema_document_at(candidate, fragment, label=label)


def _schema_document_at(
    candidate: Path, fragment: str, *, label: str = ""
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Load a document that passed `check_schema`, or fail closed.

    The `check_schema` pass is part of every document read, including describe.
    A document that fails it therefore never outlives the failing call: the
    failure clears the caches, and no caller can re-cache it by a path that
    skips the check.
    """

    try:
        document = _parsed_schema_file(candidate)
    except (OSError, ValueError) as exc:
        # ValueError covers json.JSONDecodeError and a non-UTF-8 file's
        # UnicodeDecodeError, which is not an OSError and used to escape raw.
        raise _schema_unavailable("platform-service schema is unavailable") from exc
    if not isinstance(document, Mapping):
        raise _schema_unavailable("platform-service schema must be an object")
    try:
        schema = _json_pointer(document, fragment.removeprefix("/"))
    except PlatformServiceNotAvailable:
        _clear_schema_caches()
        raise
    if not isinstance(schema, Mapping):
        raise _schema_unavailable("platform-service schema fragment must be an object")
    try:
        _checked_validator_type(candidate)
    except Exception as exc:
        subject = f"{label} schema" if label else "schema"
        raise _schema_unavailable(f"platform-service {subject} could not be evaluated") from exc
    return document, schema


def _validate_schema(value: Any, reference: str, *, label: str) -> None:
    candidate, fragment = _schema_location(reference)
    _schema_document_at(candidate, fragment, label=label)
    try:
        validator = _compiled_schema_validator(candidate, fragment)
        validator.validate(value)
    except ValidationError as exc:
        raise PlatformServiceSchemaError(
            f"platform-service {label} does not match its closed schema"
        ) from exc
    except Exception as exc:
        raise _schema_unavailable(
            f"platform-service {label} schema could not be evaluated"
        ) from exc


def _trusted_request_context(
    context: PlatformServiceInvocationContext,
) -> dict[str, Any]:
    return {
        "organization_id": str(context.organization.id),
        "actor_id": str(getattr(context.actor, "pk", None) or getattr(context.actor, "id", None)),
        "permission_scope": list(context.permission_scope),
        "purpose": context.purpose,
        "request_id": context.request_id,
    }


def _validated_service_request(
    context: PlatformServiceInvocationContext,
    request: Mapping[str, Any],
    reference: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate canonical input while keeping trusted context model-inaccessible."""

    model_request = dict(request)
    if "context" in model_request:
        raise PlatformServiceAccessDenied(
            "platform-service request context is issued by the server"
        )
    _document, request_schema = _schema_document(reference, label="request")
    properties = request_schema.get("properties")
    canonical_request = dict(model_request)
    if isinstance(properties, Mapping) and "context" in properties:
        canonical_request["context"] = _trusted_request_context(context)
    _validate_schema(canonical_request, reference, label="request")
    return model_request, canonical_request


def _model_visible_request_schema(
    request_schema: Mapping[str, Any],
) -> dict[str, Any]:
    """Remove server-owned context from the schema shown to the model."""

    projected = copy.deepcopy(dict(request_schema))
    properties = projected.get("properties")
    if isinstance(properties, dict):
        properties.pop("context", None)
    required = projected.get("required")
    if isinstance(required, list):
        projected["required"] = [field for field in required if field != "context"]
    return projected


def _receipt_ref(result: Mapping[str, Any]) -> str:
    direct = str(result.get("receipt_ref") or "").strip()
    if direct:
        return direct
    direct_receipt_id = str(result.get("receipt_id") or "").strip()
    if direct_receipt_id:
        return direct_receipt_id
    receipt = result.get("receipt")
    if isinstance(receipt, str) and receipt.strip():
        return receipt.strip()
    if isinstance(receipt, Mapping):
        for key in ("receipt_ref", "receipt_id", "request_id", "id"):
            value = str(receipt.get(key) or "").strip()
            if value:
                return value
    raise PlatformServiceSchemaError("platform-service result must link an authoritative receipt")


def platform_service_payload_hash(value: Any) -> str:
    """Return the canonical hash used by platform-service gateway outcomes."""

    return _sha256(value)


def platform_service_invocation_request_id(
    *,
    parent_request_id: str,
    operation: str,
    request_hash: str,
) -> str:
    """Bind one service invocation identity to its parent and request payload."""

    parent = str(parent_request_id or "").strip()
    normalized_operation = str(operation or "").strip()
    normalized_request_hash = str(request_hash or "").strip().lower()
    if (
        not parent
        or not normalized_operation
        or re.fullmatch(r"[0-9a-f]{64}", normalized_request_hash) is None
    ):
        raise PlatformServiceSchemaError(
            "parent request, operation, and canonical request hash are required"
        )
    return ":".join(
        (
            parent[:120],
            hashlib.sha256(parent.encode("utf-8")).hexdigest()[:16],
            normalized_operation[:40],
            normalized_request_hash[:32],
        )
    )


def discover_platform_service_interfaces(
    context: PlatformServiceInvocationContext,
    *,
    search: str = "",
    service_key: str = "",
    cursor: str = "",
    page_size: int = DEFAULT_DISCOVERY_PAGE_SIZE,
    model_visible: bool = True,
) -> dict[str, Any]:
    _trusted(context)
    if (
        isinstance(page_size, bool)
        or not isinstance(page_size, int)
        or not 1 <= page_size <= MAX_DISCOVERY_PAGE_SIZE
    ):
        raise PlatformServiceGatewayError("invalid discovery page size")
    needle = str(search or "").strip().casefold()
    search_terms = {token for token in re.findall(r"[a-z0-9]+", needle) if len(token) >= 3}
    service_filter = str(service_key or "").strip()
    rows: list[dict[str, Any]] = []
    for identity, interface in _interface_rows():
        canonical_service = identity[: -(len(interface.key) + 1)]
        if service_filter and canonical_service != service_filter:
            continue
        try:
            _authorize_interface(
                context,
                interface,
                model_visible=model_visible,
            )
        except PlatformServiceAccessDenied:
            continue
        operations = interface.model_visible_operations if model_visible else interface.operations
        if not operations:
            continue
        haystack = " ".join(
            (identity, interface.description, canonical_service, *operations)
        ).casefold()
        if needle and needle not in haystack and not any(term in haystack for term in search_terms):
            continue
        rows.append(
            {
                "interface_identity": identity,
                "version": interface.version,
                "service_key": canonical_service,
                "interface_key": interface.key,
                "description": interface.description,
                "operations": list(operations),
            }
        )

    signature = _sha256(
        {
            "search": needle,
            "service_key": service_filter,
            "consumer_surface": context.consumer_surface,
            "model_visible": model_visible,
            "page_size": page_size,
        }
    )
    offset = 0
    if cursor:
        try:
            padded = cursor + "=" * (-len(cursor) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            if (
                not isinstance(decoded, Mapping)
                or decoded.get("signature") != signature
                or isinstance(decoded.get("offset"), bool)
                or not isinstance(decoded.get("offset"), int)
                or decoded["offset"] < 0
            ):
                raise ValueError
            offset = decoded["offset"]
        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
            raise PlatformServiceGatewayError("invalid platform-service discovery cursor") from exc
    if offset > len(rows):
        raise PlatformServiceGatewayError(
            "platform-service discovery cursor is beyond available results"
        )
    end = min(len(rows), offset + page_size)
    has_more = end < len(rows)
    next_cursor = ""
    if has_more:
        next_cursor = (
            base64.urlsafe_b64encode(_canonical_json({"offset": end, "signature": signature}))
            .decode("ascii")
            .rstrip("=")
        )
    return {
        "interfaces": rows[offset:end],
        "counts": {"matched": len(rows), "returned": end - offset},
        "has_more": has_more,
        "next_cursor": next_cursor,
    }


def describe_platform_service_interface(
    context: PlatformServiceInvocationContext,
    *,
    interface_identity: str,
    version: str,
    operation: str,
    model_visible: bool = True,
) -> dict[str, Any]:
    interface = resolve_platform_service_interface(interface_identity, version)
    _authorize_interface(
        context,
        interface,
        operation=operation,
        model_visible=model_visible,
    )
    _request_document, request_schema = _schema_document(interface.request_schema)
    _result_document, result_schema = _schema_document(interface.result_schema)
    return {
        "interface_identity": str(interface_identity).strip(),
        "version": interface.version,
        "operation": str(operation).strip(),
        "description": interface.description,
        "schemas": {
            "request": (
                _model_visible_request_schema(request_schema)
                if model_visible
                else copy.deepcopy(dict(request_schema))
            ),
            "result": copy.deepcopy(dict(result_schema)),
        },
        "required_controls": list(interface.required_controls),
    }


def invoke_platform_service(
    context: PlatformServiceInvocationContext,
    *,
    interface_identity: str,
    version: str,
    operation: str,
    request: Mapping[str, Any],
    model_visible: bool = False,
) -> PlatformServiceInvocationOutcome:
    interface = resolve_platform_service_interface(interface_identity, version)
    normalized_operation = str(operation or "").strip()
    _authorize_interface(
        context,
        interface,
        operation=normalized_operation,
        model_visible=model_visible,
    )
    if not isinstance(request, Mapping):
        raise PlatformServiceSchemaError("platform-service request must be an object")
    normalized_request, canonical_request = _validated_service_request(
        context,
        request,
        interface.request_schema,
    )
    request_hash = _sha256(canonical_request)
    invocation_request_id = platform_service_invocation_request_id(
        parent_request_id=context.request_id,
        operation=normalized_operation,
        request_hash=request_hash,
    )
    invocation_context = replace(
        context,
        request_id=invocation_request_id,
    )
    key = (
        str(interface_identity).strip(),
        interface.version,
        normalized_operation,
    )
    with _HANDLER_LOCK:
        handler = _HANDLERS.get(key)
    if handler is None:
        raise PlatformServiceNotAvailable("platform-service operation has no registered handler")
    raw_result = handler(invocation_context, normalized_request)
    if not isinstance(raw_result, Mapping):
        raise PlatformServiceSchemaError("platform-service result must be an object")
    result = dict(raw_result)
    _validate_schema(result, interface.result_schema, label="result")
    receipt_ref = _receipt_ref(result)
    return PlatformServiceInvocationOutcome(
        interface_identity=key[0],
        version=key[1],
        operation=key[2],
        request_hash=request_hash,
        result_hash=_sha256(result),
        receipt_ref=receipt_ref,
        result=result,
    )


__all__ = [
    "PlatformServiceAccessDenied",
    "PlatformServiceGatewayError",
    "PlatformServiceHandlerConflict",
    "PlatformServiceInvocationContext",
    "PlatformServiceInvocationOutcome",
    "PlatformServiceNotAvailable",
    "PlatformServiceSchemaError",
    "clear_platform_service_handlers_for_tests",
    "clear_platform_service_schema_cache_for_tests",
    "describe_platform_service_interface",
    "discover_platform_service_interfaces",
    "invoke_platform_service",
    "isolated_platform_service_handlers_for_tests",
    "platform_service_invocation_request_id",
    "platform_service_payload_hash",
    "platform_service_handler_parity_issues",
    "register_platform_service_handler",
    "resolve_platform_service_interface",
]
