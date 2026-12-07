"""The seam the Organization Knowledge owner registers its canonical operations on.

WHY A PORT AND NOT AN IMPORT. ``knowledge_inputs`` is the boundary, not the
store: Organization Knowledge owns intake storage (``services.publish``),
accepted-publication reads (``lifecycle.resolve_accepted``), briefs
(``playbook.Brief``) and typed relationships. Importing those modules from here
would make this app a second caller of the ORM with its own idea of the contract,
and would make the boundary unimportable whenever Organization Knowledge is
mid-extraction -- exactly the coupling the source tree's ``ports.py`` idiom
exists to avoid.

So the owning surface registers three operations at its own startup:

:func:`register_intake_delivery`
    ``deliver(envelope) -> result``: persist the non-activating intake and, when
    the binding named a claim type, the declared candidate. The envelope is
    produced by :mod:`knowledge_inputs.service` and is already validated against
    the organization's active binding.

:func:`register_output_reader`
    ``read(request) -> payload``: one reader per governed output kind
    (``accepted_fact``, ``grounded_brief``, ``typed_relationship``). The request
    carries the binding's allow-lists so the reader can filter in the store, and
    the boundary verifies the answer stays inside them.

:func:`register_outcome_observer`
    ``observe(envelope) -> receipt``: record an authoritative terminal outcome
    against a registered outcome observer contract. This never activates
    knowledge; the registry's ``observe_outcome`` says so explicitly.

A port that was never registered fails closed with a plain, named reason. There
is deliberately no fallback implementation: a stub that "looks like it worked" is
how an unwired surface becomes a silent data loss.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from organization_knowledge.registries import OrganizationKnowledgeRegistry, knowledge_registry

from .bindings import OUTPUT_KINDS


class StoreRefusal(ValueError):
    """The canonical store refused a validated binding request."""


class KnowledgeInputsUnavailable(RuntimeError):
    """A knowledge port was called before its owning surface registered it."""


#: ``deliver(envelope) -> result``. ``result`` must carry ``revision_id``.
IntakeDelivery = Callable[[Mapping[str, Any]], Mapping[str, Any]]
#: ``read(request) -> payload``. ``payload`` must carry ``rows``.
OutputReader = Callable[[Mapping[str, Any]], Mapping[str, Any]]
#: ``observe(envelope) -> result``. ``result`` must carry ``outcome_ref``.
OutcomeObserver = Callable[[Mapping[str, Any]], Mapping[str, Any]]

_INTAKE_DELIVERY: dict[str, IntakeDelivery] = {}
_OUTPUT_READERS: dict[str, OutputReader] = {}
_OUTCOME_OBSERVERS: dict[str, OutcomeObserver] = {}

#: One fixed key: the store is the store, so a second registration of a different
#: callable is a wiring mistake rather than an alternative.
INTAKE_DELIVERY_KEY = "organization_knowledge_intake"


def register_intake_delivery(delivery: IntakeDelivery) -> None:
    """Register the canonical intake delivery operation.

    Keyed by name, exactly as ``organization_knowledge.ports._register`` is: a
    repeated ``ready()`` replaces that one entry and never doubles it, which is
    what makes app startup idempotent.
    """

    if not callable(delivery):
        raise TypeError("intake delivery must be callable")
    _INTAKE_DELIVERY[INTAKE_DELIVERY_KEY] = delivery


def register_output_reader(kind: str, reader: OutputReader) -> None:
    """Register the reader for one governed output kind."""

    if kind not in OUTPUT_KINDS:
        raise ValueError(f"'{kind}' is not a governed output kind")
    if not callable(reader):
        raise TypeError("output reader must be callable")
    _OUTPUT_READERS[kind] = reader


def register_outcome_observer(observer_key: str, observer: OutcomeObserver) -> None:
    """Register the observer for one contract key, which must already be registered."""

    if not callable(observer):
        raise TypeError("outcome observer must be callable")
    _OUTCOME_OBSERVERS[observer_key] = observer


def intake_delivery_registered() -> bool:
    return INTAKE_DELIVERY_KEY in _INTAKE_DELIVERY


def deliver_intake(envelope: Mapping[str, Any]) -> Mapping[str, Any]:
    """Deliver one validated intake envelope, or refuse by name."""

    delivery = _INTAKE_DELIVERY.get(INTAKE_DELIVERY_KEY)
    if delivery is None:
        raise KnowledgeInputsUnavailable(
            "knowledge intake is not wired on this server yet: no Organization Knowledge "
            "intake delivery is registered, so a submission would be recorded nowhere"
        )
    return dict(delivery(dict(envelope)))


def read_output(kind: str, request: Mapping[str, Any]) -> Mapping[str, Any]:
    """Read one governed output kind, or refuse by name."""

    reader = _OUTPUT_READERS.get(kind)
    if reader is None:
        raise KnowledgeInputsUnavailable(
            f"reading '{kind}' is not wired on this server yet: no reader is registered "
            "for that output kind"
        )
    return dict(reader(dict(request)))


def observe_outcome(
    observer_key: str,
    envelope: Mapping[str, Any],
    *,
    registry: OrganizationKnowledgeRegistry = knowledge_registry,
) -> Mapping[str, Any]:
    """Record one authoritative terminal outcome through its registered observer."""

    if observer_key not in registry.observers:
        raise KnowledgeInputsUnavailable(f"outcome observer '{observer_key}' is not registered")
    observer = _OUTCOME_OBSERVERS.get(observer_key)
    if observer is None:
        raise KnowledgeInputsUnavailable(
            f"recording outcomes for '{observer_key}' is not wired on this server yet"
        )
    return dict(observer(dict(envelope)))


def registered_output_kinds() -> tuple[str, ...]:
    return tuple(sorted(_OUTPUT_READERS))


def clear_ports_for_tests() -> None:
    """Drop every registration. Test-support only, and named so it cannot be mistaken."""

    _INTAKE_DELIVERY.clear()
    _OUTPUT_READERS.clear()
    _OUTCOME_OBSERVERS.clear()


__all__ = [
    "INTAKE_DELIVERY_KEY",
    "IntakeDelivery",
    "KnowledgeInputsUnavailable",
    "OutcomeObserver",
    "OutputReader",
    "clear_ports_for_tests",
    "deliver_intake",
    "intake_delivery_registered",
    "observe_outcome",
    "read_output",
    "register_intake_delivery",
    "register_outcome_observer",
    "register_output_reader",
    "registered_output_kinds",
]
