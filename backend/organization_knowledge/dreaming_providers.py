"""The platform reads nightly dreaming computes from, supplied by the surfaces that own them.

Dreaming lives in ``organization_knowledge``, which may not import ``ai_agents``, ``capacitor``
or ``sequences``. It depends only on the structural shapes below. The owning surface registers
the real loader and observation computer at app startup (``ai_agents.dreaming_registration``).
The observation core's ``PeriodRead`` and ``Observation`` already carry these attributes, so the
core is not changed and nothing is converted on the way in or out.

A night with no registration is refused with :class:`DreamingProvidersNotRegisteredError`
before any platform read, so it can never complete as a quiet, empty night.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol, runtime_checkable

from .services import KnowledgeServiceError

#: Weekly periods read per night. It must equal the observation core's default window; the
#: ai_agents registration test pins that equality.
READ_WINDOW_WEEKS = 8


@runtime_checkable
class PlatformPeriodRead(Protocol):
    """One cited weekly read: the attributes dreaming cites and the observation core computes from."""

    @property
    def read_id(self) -> str: ...

    @property
    def organization_id(self) -> str: ...

    @property
    def period_start(self) -> date: ...

    @property
    def period_end(self) -> date: ...

    @property
    def population_size(self) -> int: ...

    @property
    def measured_count(self) -> int: ...

    @property
    def actual(self) -> float: ...

    @property
    def target(self) -> float: ...

    @property
    def measured_at(self) -> datetime: ...


class PlatformObservationArithmetic(Protocol):
    """The stated arithmetic behind a pattern: the window, the totals and the shortfall."""

    @property
    def window_start(self) -> date: ...

    @property
    def window_end(self) -> date: ...

    @property
    def periods_used(self) -> int: ...

    @property
    def observed_total(self) -> float: ...

    @property
    def target_total(self) -> float: ...

    @property
    def shortfall(self) -> float: ...

    @property
    def over_periods(self) -> int: ...


class PlatformObservation(Protocol):
    """One stated, partial, direction-only or suppressed observation, with its cited reads."""

    @property
    def observation_id(self) -> str: ...

    @property
    def observation_type(self) -> str: ...

    @property
    def surface(self) -> str: ...

    @property
    def organization_id(self) -> str: ...

    @property
    def population_id(self) -> str: ...

    @property
    def status(self) -> str: ...

    @property
    def claim(self) -> str: ...

    @property
    def falsifier(self) -> str: ...

    @property
    def arithmetic(self) -> PlatformObservationArithmetic | None: ...

    @property
    def sources(self) -> Sequence[PlatformPeriodRead]: ...

    @property
    def suppression_reasons(self) -> Sequence[str]: ...


class PeriodReadsLoader(Protocol):
    """The platform-read boundary: one organization's weekly reads, ended by ``as_of``.

    The real implementation is ``ai_agents.observation_reads.load_period_reads``. It must
    return only the named organization's reads, at most ``weeks`` of them, in week order.
    Dreaming checks the organization on every read it gets back.

    Coverage the observation core relies on: ``population_size`` counts every member with
    any data in the week, ``measured_count`` only those with all seven days, and ``actual``
    and ``target`` cover the measured members only. A week with an unmeasured member
    therefore reads as a named gap and is never folded into a pattern. A week from a
    degraded run carries ``outage``.

    The loader issues its own queries and binds no tenant scope, so dreaming calls it
    inside the scope binding.
    """

    def __call__(
        self, organization_id: uuid.UUID, as_of: date, *, weeks: int = READ_WINDOW_WEEKS
    ) -> Sequence[PlatformPeriodRead]: ...


class ObservationComputer(Protocol):
    """Turns one organization's cited reads into observations, as of one instant.

    Dreaming cites each observation's ``sources`` and refuses any that name a read of
    another organization, so a computer must cite only the reads it was given.
    """

    def __call__(
        self, reads: Sequence[PlatformPeriodRead], as_of: datetime
    ) -> Sequence[PlatformObservation]: ...


class DreamingProvidersNotRegisteredError(KnowledgeServiceError):
    """Nightly dreaming has no platform loader or observation computer registered."""


@dataclass(frozen=True, slots=True)
class DreamingProviders:
    loader: PeriodReadsLoader
    computer: ObservationComputer


_providers: DreamingProviders | None = None


def register_dreaming_providers(
    *, loader: PeriodReadsLoader, computer: ObservationComputer
) -> None:
    """Register the platform loader and observation computer. Called once, at app startup."""

    global _providers
    _providers = DreamingProviders(loader=loader, computer=computer)


def get_dreaming_providers() -> DreamingProviders:
    """The registered pair. Refuses, naming what to register, when none is registered."""

    if _providers is None:
        raise DreamingProvidersNotRegisteredError(
            "nightly dreaming has no registered platform providers: register a period-reads "
            "loader and an observation computer with "
            "organization_knowledge.dreaming_providers.register_dreaming_providers at app "
            "startup (ai_agents registers the Aria pair in ai_agents.dreaming_registration "
            "from AppConfig.ready)"
        )
    return _providers


@dataclass(frozen=True, slots=True)
class PhrasingRequest:
    """One page the phrasing provider is asked about: its title and a bounded excerpt."""

    slug: str
    title: str
    text: str


@dataclass(frozen=True, slots=True)
class PhrasingResult:
    """Other ways of asking, by page slug, and how many model turns producing them took."""

    phrases: Mapping[str, Sequence[str]]
    model_turns: int


class PhrasingUnavailableError(KnowledgeServiceError):
    """The phrasing provider could not run (no model configured, or the model failed).

    Tending records this reason in the night's receipt and carries on with the work that
    needs no model. It is never turned into invented phrasing.
    """


class PagePhraser(Protocol):
    """Gives other ways a person might ask about each page. A model in production.

    It must return phrases only for the slugs it was given and only for this
    organization. Tending cleans every phrase it gets back before using it.
    """

    def __call__(
        self, organization_id: uuid.UUID, pages: Sequence[PhrasingRequest]
    ) -> PhrasingResult: ...


_phraser: PagePhraser | None = None


def register_page_phraser(phraser: PagePhraser | None) -> None:
    """Register (or with ``None`` clear) the page phraser. Called once, at app startup."""

    global _phraser
    _phraser = phraser


def get_page_phraser() -> PagePhraser | None:
    """The registered phraser, or ``None``: tending then skips phrasing and says so."""

    return _phraser


__all__ = [
    "PagePhraser",
    "PhrasingRequest",
    "PhrasingResult",
    "PhrasingUnavailableError",
    "READ_WINDOW_WEEKS",
    "DreamingProviders",
    "DreamingProvidersNotRegisteredError",
    "ObservationComputer",
    "PeriodReadsLoader",
    "PlatformObservation",
    "PlatformObservationArithmetic",
    "PlatformPeriodRead",
    "get_dreaming_providers",
    "get_page_phraser",
    "register_dreaming_providers",
    "register_page_phraser",
]
