"""Production A6.9 effect-once boundary.

The provider idempotency key is derived only from ``outbox_ref``.  A durable
receipt suppresses later provider calls.  A reservation without a receipt is
not success: delivery retries the provider with the same key so the provider
can reconcile a prior success whose receipt was not persisted locally.

TWO ENTRY POINTS, NOT ONE, AND THE SPLIT IS DELIBERATE.  ``deliver_effect_once``
is the whole boundary for a caller whose key comes from an ``outbox_ref`` UUID:
it derives the key, calls the provider and records the receipt.
``record_effect_receipt`` is the receipt half on its own, for a caller whose key
comes from a DOMAIN identity instead -- such a caller cannot use
``deliver_effect_once`` at all, because that boundary computes the key
internally and offers no way to supply one.  Before this split the receipt half
was the private ``_persist_receipt``, so a domain-keyed caller had no sanctioned
way to record a receipt and one was measured re-implementing the conditional
update by hand (``churn/tasks.py``).  There is now ONE implementation, and
``deliver_effect_once`` routes through it.

``reserve_or_get_receipt`` takes an opt-in ``lock``.  ``lock=False`` is the
default and is the pre-existing behavior byte for byte.  ``lock=True`` re-reads
the reserved row under ``SELECT ... FOR UPDATE`` on the same alias, for a caller
that must serialize a read-decide-write sequence on the ledger row.  The lock
exists only inside the caller's ``transaction.atomic`` block; a caller outside
one is refused before anything is written.

No provider is enrolled merely by this module existing.  A caller may use
this boundary only when its provider accepts and honors the supplied
``idempotency_key``.
"""

from __future__ import annotations

from typing import Any, Callable
from uuid import UUID

from django.db import transaction

from task_outbox.contracts import JsonValue, canonical_json, canonical_request_hash
from task_outbox.effect_ledger import EffectLedger


class EffectOnceError(RuntimeError):
    """Base error for an invalid or irreconcilable effect-once result."""


class MissingProviderReceipt(EffectOnceError):
    """The provider returned no receipt, so the effect cannot be completed."""


class ReceiptReconciliationConflict(EffectOnceError):
    """The provider returned a receipt that conflicts with the durable receipt."""


ProviderCallback = Callable[..., JsonValue]


def derive_effect_key(outbox_ref: UUID | str) -> str:
    """Return the provider-safe A6.9 key derived solely from ``outbox_ref``."""

    try:
        normalized_ref = UUID(str(outbox_ref))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("outbox_ref must be a UUID or UUID string") from exc
    return canonical_request_hash({"outbox_ref": str(normalized_ref)})


def reserve_or_get_receipt(
    *,
    organization: Any,
    effect_kind: str,
    effect_key: str,
    using: str | None = None,
    lock: bool = False,
) -> tuple[bool, EffectLedger]:
    """Race-safely reserve or fetch one tenant-scoped effect ledger row.

    ``lock=True`` re-reads the returned row under ``SELECT ... FOR UPDATE`` on
    the same alias, so two deliveries of one effect serialize on the row rather
    than both proceeding from the same pre-write state.  The lock lives only as
    long as the caller's ``transaction.atomic`` block.

    THE REFUSAL PRECEDES EVERY WRITE, AND THAT ORDERING IS THE POINT.
    ``get_or_create`` would commit the reservation first, and a reservation
    whose receipt can never follow is exactly the state this module's docstring
    is written around: the next, correct delivery reads ``created=False`` and
    reports the effect as already applied.  A caller error must not burn a key,
    so the autocommit check runs before the reservation is attempted.
    """

    if organization is None:
        raise ValueError("organization is required")
    if not isinstance(effect_kind, str) or not effect_kind.strip():
        raise ValueError("effect_kind must be a non-empty string")
    if not isinstance(effect_key, str) or not effect_key.strip():
        raise ValueError("effect_key must be a non-empty string")
    if lock and transaction.get_autocommit(using=using):
        raise transaction.TransactionManagementError(
            "reserve_or_get_receipt(lock=True) must be called inside "
            "transaction.atomic: refusing before any write so that a caller "
            "error does not burn the reservation"
        )

    manager = EffectLedger.all_objects
    if using is not None:
        manager = manager.using(using)
    row, created = manager.get_or_create(
        organization=organization,
        effect_kind=effect_kind,
        effect_key=effect_key,
    )
    if not lock:
        return created, row
    return created, manager.select_for_update().get(pk=row.pk)


def record_effect_receipt(
    *,
    row: EffectLedger,
    receipt: JsonValue,
    using: str | None = None,
) -> JsonValue:
    """Conditionally commit and re-read the one authoritative receipt.

    The conditional ``receipt__isnull=True`` update makes the FIRST writer win,
    so two workers that both reached the provider cannot overwrite one
    another -- the provider's own idempotency key collapsed those invocations to
    one external effect, and this row is the local proof of it.  The re-read is
    what turns "I wrote something" into "the recorded receipt is exactly mine":
    a different receipt already stored for this effect is a reconciliation
    conflict, not a success.
    """

    canonical_json(receipt)
    manager = EffectLedger.all_objects
    if using is not None:
        manager = manager.using(using)
    manager.filter(pk=row.pk, receipt__isnull=True).update(receipt=receipt)
    recorded = manager.get(pk=row.pk).receipt
    if recorded is None:
        raise MissingProviderReceipt("effect receipt was not persisted")
    if recorded != receipt:
        raise ReceiptReconciliationConflict(
            "provider receipt conflicts with the receipt already recorded for this effect"
        )
    return recorded


def deliver_effect_once(
    *,
    organization: Any,
    effect_kind: str,
    outbox_ref: UUID | str,
    provider: ProviderCallback,
    using: str | None = None,
) -> JsonValue:
    """Deliver or replay one effect under the ratified A6.9 contract.

    The database is deliberately not locked across the provider call.  Two
    workers may therefore invoke the provider concurrently, but both supply
    the exact same idempotency key.  Provider idempotency collapses those
    invocations to one external effect.

    If the provider succeeds and local receipt persistence fails, this call
    raises.  Redelivery finds the receipt-null reservation and invokes the
    provider again with the same key, allowing provider-side reconciliation.
    """

    if not callable(provider):
        raise TypeError("provider must be callable")

    effect_key = derive_effect_key(outbox_ref)
    _, row = reserve_or_get_receipt(
        organization=organization,
        effect_kind=effect_kind,
        effect_key=effect_key,
        using=using,
    )
    if row.receipt is not None:
        return row.receipt

    receipt = provider(idempotency_key=effect_key)
    if receipt is None:
        raise MissingProviderReceipt("provider must return a non-null receipt")
    return record_effect_receipt(row=row, receipt=receipt, using=using)
