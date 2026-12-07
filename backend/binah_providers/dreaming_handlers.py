"""The callables nightly dreaming registers, and the check it makes before writing.

The consumer (the knowledge surface) owns dreaming's write path and its receipt.
It calls two ports — a period-reads loader and an observation computer — plus an
optional page phraser. This module supplies all three from this app's own state:

* the loader reads this app's stored weekly totals for one organization only,
* the computer is the deterministic core, and refuses any read that is not one of
  its own values (a wiring error must be loud, not silently converted),
* the phraser asks the organization's configured model and refuses when there is
  none.

:func:`prepare_night` is the handler a scheduler calls first: it validates the
deployment's switches, issues the night's system context, loads the reads and
computes the observations **without writing anything**. A night that cannot be
prepared is refused before any platform read, so it can never complete as a
quiet, empty night.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Any, Protocol, runtime_checkable

from .contracts import (
    DreamingRefused,
    PhrasingRequest,
    PhrasingResult,
    PhrasingUnavailableError,
)
from .dreaming_config import DreamingSettings, read_dreaming_settings
from .dreaming_context import DreamingRunContext
from .dreaming_observation import (
    Observation,
    ObservationPolicy,
    PeriodRead,
    compute_observations,
    policy_from_settings,
)
from .dreaming_reads import READ_WINDOW_WEEKS, load_period_reads
from .phraser import phrase_pages


@runtime_checkable
class PeriodReadsLoader(Protocol):
    """The loader port. The consumer calls it with the organization and the night."""

    def __call__(
        self,
        organization_id: Any,
        as_of: date,
        *,
        weeks: int = READ_WINDOW_WEEKS,
        using: str | None = None,
    ) -> Sequence[PeriodRead]: ...


@runtime_checkable
class ObservationComputer(Protocol):
    """The computer port. The consumer calls it with reads and one instant."""

    def __call__(
        self,
        reads: Sequence[PeriodRead],
        as_of: datetime,
        *,
        policy: ObservationPolicy | None = None,
    ) -> Sequence[Observation]: ...


@runtime_checkable
class PagePhraser(Protocol):
    """The phraser port. The consumer calls it with the organization and the pages."""

    def __call__(
        self,
        organization_id: Any,
        pages: Sequence[PhrasingRequest],
        *,
        settings: DreamingSettings | None = None,
        using: str | None = None,
    ) -> PhrasingResult: ...


def load_reads(
    organization_id: Any,
    as_of: date,
    *,
    weeks: int = READ_WINDOW_WEEKS,
    using: str | None = None,
) -> Sequence[PeriodRead]:
    """The registered loader: this app's stored weekly totals for one organization."""

    return load_period_reads(organization_id, as_of, weeks=weeks, using=using)


def compute_from_reads(
    reads: Sequence[PeriodRead],
    as_of: datetime,
    *,
    policy: ObservationPolicy | None = None,
) -> Sequence[Observation]:
    """The registered computer: the pure core, fed only the core's own values."""

    if as_of.utcoffset() is None:
        raise ValueError("the observation computer needs a timezone-aware instant")
    checked: list[PeriodRead] = []
    for read in reads:
        if not isinstance(read, PeriodRead):
            raise TypeError(
                "the observation computer takes PeriodRead values from its own loader, "
                f"got {type(read).__name__}"
            )
        checked.append(read)
    return compute_observations(
        checked, as_of, policy=policy if policy is not None else ObservationPolicy()
    )


def phrase(
    organization_id: Any,
    pages: Sequence[PhrasingRequest],
    *,
    settings: DreamingSettings | None = None,
    using: str | None = None,
) -> PhrasingResult:
    """The registered phraser. Refuses, never invents, when there is no model.

    The consumer's port declares one error for "the phraser could not run"
    (``organization_knowledge.dreaming_providers.PhrasingUnavailableError``) and
    records it in the night's receipt so the rest of the night still finishes.
    This app raises its own type from :mod:`binah_providers.phraser`, so the
    adapter translates it: an untranslated type escapes the consumer's handler
    and fails the whole night for a workspace that simply has no model.
    """

    from organization_knowledge.dreaming_providers import (
        PhrasingUnavailableError as ConsumerPhrasingUnavailableError,
    )

    try:
        return phrase_pages(organization_id, pages, settings=settings, using=using)
    except PhrasingUnavailableError as exc:
        raise ConsumerPhrasingUnavailableError(str(exc)) from exc


@dataclass(frozen=True)
class DreamingHandlers:
    """The three callables, bound to one deployment's settings."""

    loader: PeriodReadsLoader
    computer: ObservationComputer
    phraser: PagePhraser
    settings: DreamingSettings

    def policy(self) -> ObservationPolicy:
        return policy_from_settings(self.settings)


def default_handlers(*, settings: DreamingSettings | None = None) -> DreamingHandlers:
    """This app's handlers for the current deployment."""

    resolved = settings or read_dreaming_settings()
    return DreamingHandlers(
        loader=load_reads,
        computer=compute_from_reads,
        phraser=phrase,
        settings=resolved,
    )


@dataclass(frozen=True)
class NightPlan:
    """Everything a night will act on, computed before anything is written."""

    context: DreamingRunContext
    reads: tuple[PeriodRead, ...]
    observations: tuple[Observation, ...]
    policy: ObservationPolicy
    settings: DreamingSettings

    @property
    def stated_count(self) -> int:
        return sum(1 for item in self.observations if item.status != "suppressed")

    @property
    def suppressed_count(self) -> int:
        return sum(1 for item in self.observations if item.status == "suppressed")


def prepare_night(
    organization_id: Any,
    night: date,
    *,
    reason: str,
    settings: DreamingSettings | None = None,
    handlers: DreamingHandlers | None = None,
    using: str | None = None,
    now: datetime | None = None,
) -> NightPlan:
    """Validate, load and compute one night. Writes nothing.

    Refusals, in the order they are checked:

    * dreaming is switched off for this workspace,
    * the settings cannot be honoured (raised by their own validation),
    * the organization or night is not usable, or the reason is blank.
    """

    resolved = settings or read_dreaming_settings()
    if not resolved.enabled:
        raise DreamingRefused("nightly dreaming is switched off for this workspace")
    active = handlers or default_handlers(settings=resolved)
    context = DreamingRunContext.for_organization(organization_id, night, reason=reason)
    as_of = now or datetime.combine(night, time.min, tzinfo=timezone.utc)
    reads = tuple(
        active.loader(context.organization_id, night, weeks=resolved.window_weeks, using=using)
    )
    observations = tuple(
        active.computer(reads, as_of, policy=active.policy())
    )
    return NightPlan(
        context=context,
        reads=reads,
        observations=observations,
        policy=active.policy(),
        settings=resolved,
    )


__all__ = [
    "DreamingHandlers",
    "NightPlan",
    "ObservationComputer",
    "PagePhraser",
    "PeriodReadsLoader",
    "compute_from_reads",
    "default_handlers",
    "load_reads",
    "phrase",
    "prepare_night",
]
