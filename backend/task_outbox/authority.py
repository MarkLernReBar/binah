"""Registered pre-effect authority validation for durable outbox work.

This module owns only the transport seam. Policy owners register validators
without making TaskOutbox import their domain models or services.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from threading import RLock
from typing import Any, TypeAlias

from task_outbox.contracts import (
    EFFECT_AUTHORITY_KINDS,
    BoundEffectAuthority,
    EffectAuthorityKind,
    EngineStageBoundEffectAuthority,
    EngineStagePreEffectAuthorityContext,
    PreEffectAuthorityContext,
    PreEffectAuthorityContextContract,
    principal_from_payload,
)

PreEffectAuthorityValidator: TypeAlias = Callable[
    [PreEffectAuthorityContextContract],
    None,
]


class AuthorityEffectOutcome(str, Enum):
    """Closed lifecycle outcome passed to policy-owned finalizers."""

    SUCCEEDED = "succeeded"


PostEffectAuthorityFinalizer: TypeAlias = Callable[
    [PreEffectAuthorityContextContract, AuthorityEffectOutcome],
    None,
]


@dataclass(frozen=True, slots=True)
class PoisonedAuthorityWork:
    """Content-free terminal retry context for a policy-owned alert."""

    org_id: Any
    outbox_ref: Any
    task_name: str
    request_hash: str
    authority_ref: Mapping[str, Any]
    safe_error_code: str
    attempt_count: int


PoisonedAuthorityHandler: TypeAlias = Callable[[PoisonedAuthorityWork], None]


@dataclass(frozen=True, slots=True)
class DeniedAuthorityWork:
    """Content-free authority denial correlated to a cancelled outbox row."""

    org_id: Any
    outbox_ref: Any
    task_name: str
    request_hash: str
    authority_ref: Mapping[str, Any]
    reason_code: str


DeniedAuthorityHandler: TypeAlias = Callable[[DeniedAuthorityWork], None]


@dataclass(frozen=True, slots=True)
class PoisonedTaskWork:
    """Content-free terminal context for a poisoned row that has no authority.

    It carries only the identity of the row. It has no payload, no principal and
    no ``authority_ref``, because the row has no authority.
    """

    org_id: Any
    outbox_ref: Any
    task_name: str


PoisonedTaskHandler: TypeAlias = Callable[[PoisonedTaskWork], None]


class AuthorityValidationError(RuntimeError):
    """Base fail-closed error for authority-tagged work."""


class MissingAuthorityValidator(AuthorityValidationError):
    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(f"no pre-effect authority validator is registered for {kind!r}")


class MissingAuthorityFinalizer(AuthorityValidationError):
    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(f"no post-effect authority finalizer is registered for {kind!r}")


class AuthorityValidationDenied(AuthorityValidationError):
    def __init__(self, *, reason_code: str = "authority_denied") -> None:
        normalized = str(reason_code or "").strip()
        if not normalized:
            raise ValueError("reason_code must not be blank")
        self.reason_code = normalized
        super().__init__(normalized)


class AuthorityEffectAlreadySatisfied(AuthorityValidationError):
    """The exact bound effect already has a durable terminal checkpoint.

    This is a successful reconciliation outcome, not an authority denial. It
    lets a swept delivery close its original outbox row after a worker crashed
    between the domain checkpoint and the outbox completion fence.
    """


class InvalidAuthorityBinding(AuthorityValidationError):
    """Authority-tagged work is incomplete, malformed, or semantically invalid."""


class DuplicateAuthorityValidator(AuthorityValidationError):
    pass


class DuplicateAuthorityFinalizer(AuthorityValidationError):
    pass


class DuplicatePoisonedAuthorityHandler(AuthorityValidationError):
    pass


class MissingPoisonedAuthorityHandler(AuthorityValidationError):
    pass


class DuplicateDeniedAuthorityHandler(AuthorityValidationError):
    pass


class MissingDeniedAuthorityHandler(AuthorityValidationError):
    pass


class DuplicatePoisonedTaskHandler(AuthorityValidationError):
    pass


_VALIDATORS: dict[EffectAuthorityKind, PreEffectAuthorityValidator] = {}
_FINALIZERS: dict[EffectAuthorityKind, PostEffectAuthorityFinalizer] = {}
_POISON_HANDLERS: dict[EffectAuthorityKind, PoisonedAuthorityHandler] = {}
_DENIAL_HANDLERS: dict[EffectAuthorityKind, DeniedAuthorityHandler] = {}
_POISONED_TASK_HANDLERS: dict[str, PoisonedTaskHandler] = {}
_VALIDATORS_LOCK = RLock()


def _normalized_task_name(task_name: object) -> str:
    if not isinstance(task_name, str) or not task_name.strip():
        raise ValueError("task_name must be a non-blank string")
    return task_name.strip()


def _normalized_kind(kind: object) -> EffectAuthorityKind:
    normalized = str(kind or "").strip()
    if normalized not in EFFECT_AUTHORITY_KINDS:
        raise ValueError(f"unsupported authority kind {normalized!r}")
    return normalized  # type: ignore[return-value]


def _context_kind(context: PreEffectAuthorityContextContract) -> EffectAuthorityKind:
    if isinstance(context, EngineStagePreEffectAuthorityContext):
        return context.kind
    return context.authority_ref.kind


def register_pre_effect_authority_validator(
    kind: EffectAuthorityKind | str,
    validator: PreEffectAuthorityValidator,
) -> None:
    """Register the sole policy callback for an authority kind.

    Re-registering the identical callable is idempotent for Django app startup.
    A different callable for the same kind fails rather than changing authority
    at runtime.
    """

    normalized_kind = _normalized_kind(kind)
    if not callable(validator):
        raise TypeError("validator must be callable")
    with _VALIDATORS_LOCK:
        existing = _VALIDATORS.get(normalized_kind)
        if existing is not None and existing is not validator:
            raise DuplicateAuthorityValidator(
                f"a pre-effect authority validator is already registered for {normalized_kind!r}"
            )
        _VALIDATORS[normalized_kind] = validator


def register_post_effect_authority_finalizer(
    kind: EffectAuthorityKind | str,
    finalizer: PostEffectAuthorityFinalizer,
) -> None:
    """Register the sole success finalizer for an authority kind."""

    normalized_kind = _normalized_kind(kind)
    if not callable(finalizer):
        raise TypeError("finalizer must be callable")
    with _VALIDATORS_LOCK:
        existing = _FINALIZERS.get(normalized_kind)
        if existing is not None and existing is not finalizer:
            raise DuplicateAuthorityFinalizer(
                f"a post-effect authority finalizer is already registered for "
                f"{normalized_kind!r}"
            )
        _FINALIZERS[normalized_kind] = finalizer


def register_poisoned_authority_handler(
    kind: EffectAuthorityKind | str,
    handler: PoisonedAuthorityHandler,
) -> None:
    """Register the domain owner that opens a terminal retry alert."""

    normalized_kind = _normalized_kind(kind)
    if not callable(handler):
        raise TypeError("handler must be callable")
    with _VALIDATORS_LOCK:
        existing = _POISON_HANDLERS.get(normalized_kind)
        if existing is not None and existing is not handler:
            raise DuplicatePoisonedAuthorityHandler(
                f"a poisoned authority handler is already registered for " f"{normalized_kind!r}"
            )
        _POISON_HANDLERS[normalized_kind] = handler


def notify_poisoned_authority_work(context: PoisonedAuthorityWork) -> None:
    """Open the policy-owned terminal alert for authority-tagged work."""

    try:
        kind = _normalized_kind(context.authority_ref.get("kind"))
    except (TypeError, ValueError) as exc:
        raise InvalidAuthorityBinding(str(exc)) from exc
    with _VALIDATORS_LOCK:
        handler = _POISON_HANDLERS.get(kind)
    if handler is None:
        if kind == EngineStageBoundEffectAuthority.kind:
            raise MissingPoisonedAuthorityHandler(
                f"no poisoned authority handler is registered for {kind!r}"
            )
        return
    result = handler(context)
    if result is not None:
        raise TypeError("poisoned authority handlers must return None")


def register_denied_authority_handler(
    kind: EffectAuthorityKind | str,
    handler: DeniedAuthorityHandler,
) -> None:
    """Register the domain owner that terminalizes pre-effect denial."""

    normalized_kind = _normalized_kind(kind)
    if not callable(handler):
        raise TypeError("handler must be callable")
    with _VALIDATORS_LOCK:
        existing = _DENIAL_HANDLERS.get(normalized_kind)
        if existing is not None and existing is not handler:
            raise DuplicateDeniedAuthorityHandler(
                f"a denied authority handler is already registered for " f"{normalized_kind!r}"
            )
        _DENIAL_HANDLERS[normalized_kind] = handler


def notify_denied_authority_work(context: DeniedAuthorityWork) -> None:
    """Terminalize the policy-owned lineage after the outbox cancel fence."""

    try:
        kind = _normalized_kind(context.authority_ref.get("kind"))
    except (TypeError, ValueError) as exc:
        raise InvalidAuthorityBinding(str(exc)) from exc
    with _VALIDATORS_LOCK:
        handler = _DENIAL_HANDLERS.get(kind)
    if handler is None:
        if kind == EngineStageBoundEffectAuthority.kind:
            raise MissingDeniedAuthorityHandler(
                f"no denied authority handler is registered for {kind!r}"
            )
        return
    result = handler(context)
    if result is not None:
        raise TypeError("denied authority handlers must return None")


def register_poisoned_task_handler(task_name: str, handler: PoisonedTaskHandler) -> None:
    """Register the domain owner of one task name for rows that poison without authority.

    The rules are the same as for :func:`register_poisoned_authority_handler`:
    registering the same handler again is harmless, a different handler for the
    same task name raises :class:`DuplicatePoisonedTaskHandler`, and the handler
    must return ``None``.

    The poison paths call the handler inside the transaction that writes the
    poison and the dead letter, on the alias of that write. The handler must read
    its alias from :func:`tenancy.connection_manager.current_tenant_db_alias` and
    must not open its own atomic on a different alias. An exception from the
    handler propagates, so the poison write rolls back:

    * In-task retry, ``TaskOutboxTask``: the execution atomic rolls back, which
      includes the effects of the task body. The row stays ``running`` until its
      lease expires, and then the lease sweep poisons it and calls the handler
      again.
    * In-task retry, ``SegmentedTaskOutboxTask``: the ``tenant_database_unit`` of
      the retry fence rolls back. The row stays ``running`` until the lease sweep
      recovers it.
    * Lease sweep: the atomic of ``sweep_expired_work`` rolls back the whole
      batch of that organization. ``sweep_expired_registered_work`` logs the
      failure, counts it and continues with the next organization.
    * DLQ reconciler: the error escapes ``reconcile_dlq``, so the SQS message is
      not deleted and SQS delivers it again.
    """

    normalized_name = _normalized_task_name(task_name)
    if not callable(handler):
        raise TypeError("handler must be callable")
    with _VALIDATORS_LOCK:
        existing = _POISONED_TASK_HANDLERS.get(normalized_name)
        if existing is not None and existing is not handler:
            raise DuplicatePoisonedTaskHandler(
                f"a poisoned task handler is already registered for {normalized_name!r}"
            )
        _POISONED_TASK_HANDLERS[normalized_name] = handler


def notify_poisoned_task_work(context: PoisonedTaskWork) -> None:
    """Call the handler registered for a poisoned row that has no authority.

    No registered handler is a no-op. A handler exception is not caught.
    """

    with _VALIDATORS_LOCK:
        handler = _POISONED_TASK_HANDLERS.get(context.task_name)
    if handler is None:
        return
    result = handler(context)
    if result is not None:
        raise TypeError("poisoned task handlers must return None")


def validate_pre_effect_authority(
    *,
    org_id: object,
    principal: Mapping[str, Any],
    authority_ref: Mapping[str, Any] | None,
) -> PreEffectAuthorityContextContract | None:
    """Reconstruct trusted context and run the registered pre-effect validator."""

    if authority_ref is None:
        return None
    try:
        principal_value = principal_from_payload(principal)
        if authority_ref.get("kind") == EngineStageBoundEffectAuthority.kind:
            authority = EngineStageBoundEffectAuthority.from_payload(authority_ref)
            context: PreEffectAuthorityContextContract = (
                EngineStagePreEffectAuthorityContext.from_bound_authority(
                    org_id=org_id,
                    principal=principal_value,
                    authority=authority,
                )
            )
            authority_kind: EffectAuthorityKind = authority.kind
        else:
            authority = BoundEffectAuthority.from_payload(authority_ref)
            context = PreEffectAuthorityContext.from_bound_authority(
                org_id=org_id,
                principal=principal_value,
                authority=authority,
            )
            authority_kind = authority.kind
    except (TypeError, ValueError) as exc:
        raise InvalidAuthorityBinding(str(exc)) from exc
    with _VALIDATORS_LOCK:
        validator = _VALIDATORS.get(authority_kind)
    if validator is None:
        raise MissingAuthorityValidator(authority_kind)
    result = validator(context)
    if result is not None:
        raise TypeError("pre-effect authority validators must return None")
    return context


def require_post_effect_authority_finalizer(
    context: PreEffectAuthorityContextContract | None,
) -> None:
    """Fail before the task body if tagged work has no completion authority."""

    if context is None:
        return
    with _VALIDATORS_LOCK:
        finalizer = _FINALIZERS.get(_context_kind(context))
    if finalizer is None:
        raise MissingAuthorityFinalizer(_context_kind(context))


def finalize_post_effect_authority(
    context: PreEffectAuthorityContextContract | None,
    *,
    outcome: AuthorityEffectOutcome,
) -> None:
    """Finalize one successfully executed effect without exposing its raw result."""

    if context is None:
        return
    if outcome is not AuthorityEffectOutcome.SUCCEEDED:
        raise ValueError("post-effect authority finalization only accepts success")
    with _VALIDATORS_LOCK:
        finalizer = _FINALIZERS.get(_context_kind(context))
    if finalizer is None:
        raise MissingAuthorityFinalizer(_context_kind(context))
    result = finalizer(context, outcome)
    if result is not None:
        raise TypeError("post-effect authority finalizers must return None")


@contextmanager
def override_pre_effect_authority_validator_for_test(
    kind: EffectAuthorityKind | str,
    validator: PreEffectAuthorityValidator | None,
) -> Iterator[None]:
    """Temporarily replace one validator for isolated tests."""

    normalized_kind = _normalized_kind(kind)
    if validator is not None and not callable(validator):
        raise TypeError("validator must be callable")
    with _VALIDATORS_LOCK:
        previous = _VALIDATORS.get(normalized_kind)
        if validator is None:
            _VALIDATORS.pop(normalized_kind, None)
        else:
            _VALIDATORS[normalized_kind] = validator
    try:
        yield
    finally:
        with _VALIDATORS_LOCK:
            if previous is None:
                _VALIDATORS.pop(normalized_kind, None)
            else:
                _VALIDATORS[normalized_kind] = previous


@contextmanager
def override_post_effect_authority_finalizer_for_test(
    kind: EffectAuthorityKind | str,
    finalizer: PostEffectAuthorityFinalizer | None,
) -> Iterator[None]:
    """Temporarily replace one finalizer for isolated tests."""

    normalized_kind = _normalized_kind(kind)
    if finalizer is not None and not callable(finalizer):
        raise TypeError("finalizer must be callable")
    with _VALIDATORS_LOCK:
        previous = _FINALIZERS.get(normalized_kind)
        if finalizer is None:
            _FINALIZERS.pop(normalized_kind, None)
        else:
            _FINALIZERS[normalized_kind] = finalizer
    try:
        yield
    finally:
        with _VALIDATORS_LOCK:
            if previous is None:
                _FINALIZERS.pop(normalized_kind, None)
            else:
                _FINALIZERS[normalized_kind] = previous


@contextmanager
def override_poisoned_task_handler_for_test(
    task_name: str,
    handler: PoisonedTaskHandler | None,
) -> Iterator[None]:
    """Temporarily replace one poisoned task handler for isolated tests."""

    normalized_name = _normalized_task_name(task_name)
    if handler is not None and not callable(handler):
        raise TypeError("handler must be callable")
    with _VALIDATORS_LOCK:
        previous = _POISONED_TASK_HANDLERS.get(normalized_name)
        if handler is None:
            _POISONED_TASK_HANDLERS.pop(normalized_name, None)
        else:
            _POISONED_TASK_HANDLERS[normalized_name] = handler
    try:
        yield
    finally:
        with _VALIDATORS_LOCK:
            if previous is None:
                _POISONED_TASK_HANDLERS.pop(normalized_name, None)
            else:
                _POISONED_TASK_HANDLERS[normalized_name] = previous
