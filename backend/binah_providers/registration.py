"""The one place this app is bound to the surfaces that consume it.

The knowledge surface may not import this app, so it declares ports and this app
fills them at startup. Each binding is attempted independently and reported: a
deployment where one port fails to bind still runs, and the report says which
one, why, and what the consumer will therefore refuse to do. Nothing here
swallows a failure into silence — an unbound port is a named line in the report
and a log line at warning level.

Residual adapters (deliberate, listed in ``RESIDUALS`` so nobody hunts for the
missing piece):

* page reading fetches directly through this app's SSRF boundary, instead of a
  per-tenant retrieval provider;
* the model comes from this app's ``ProviderSettings`` row, not a users/tenancy
  settings table;
* weekly reads come from this app's ``ObservationPeriodRead`` table, not another
  surface's projection storage;
* phrasing is one OpenAI-shaped HTTP call, not an agent runtime;
* private notes live in this app's table, not an agent-runtime store.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from .contracts import PageUnavailable

logger = logging.getLogger(__name__)

CONSUMER_PORTS_MODULE = "organization_knowledge.ports"
CONSUMER_INGEST_MODULE = "organization_knowledge.brain_ingest"
CONSUMER_DREAMING_MODULE = "organization_knowledge.dreaming_providers"

#: External adapters this app replaces with its own implementation. Reported so
#: the integration is explicit rather than discovered from a stack trace.
RESIDUALS: tuple[str, ...] = (
    "page reading: direct fetch through binah_providers.ssrf, not a tenant retrieval provider",
    "model configuration: binah_providers.ProviderSettings, not a users/tenancy AI settings table",
    "dreaming weekly reads: binah_providers.ObservationPeriodRead, not a capacity/cadence projection",
    "page phrasing: one OpenAI-shaped chat completion, not an agent runtime",
    "private notes: binah_providers.PrivateNote, not an agent-runtime memory store",
)


@dataclass(frozen=True)
class PortBinding:
    """One port's outcome."""

    port: str
    target: str
    bound: bool
    detail: str = ""

    def line(self) -> str:
        state = "bound" if self.bound else "NOT bound"
        tail = f": {self.detail}" if self.detail else ""
        return f"{self.port} -> {self.target} [{state}]{tail}"


@dataclass(frozen=True)
class RegistrationReport:
    """What bound, what did not, and what this app replaces."""

    bindings: tuple[PortBinding, ...] = field(default_factory=tuple)
    residuals: tuple[str, ...] = RESIDUALS

    @property
    def bound_count(self) -> int:
        return sum(1 for binding in self.bindings if binding.bound)

    @property
    def missing(self) -> tuple[PortBinding, ...]:
        return tuple(binding for binding in self.bindings if not binding.bound)

    @property
    def complete(self) -> bool:
        return bool(self.bindings) and not self.missing

    def summary(self) -> str:
        lines = [binding.line() for binding in self.bindings]
        if self.missing:
            lines.append(
                f"{len(self.missing)} of {len(self.bindings)} ports are unbound; "
                "the consumer refuses the work those ports carry"
            )
        else:
            lines.append(f"all {len(self.bindings)} ports bound")
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "bindings": [
                {
                    "port": binding.port,
                    "target": binding.target,
                    "bound": binding.bound,
                    "detail": binding.detail,
                }
                for binding in self.bindings
            ],
            "residuals": list(self.residuals),
        }


def _binding(port: str, target: str, action: Any) -> PortBinding:
    """Run one registration call and describe the outcome without raising."""

    try:
        action()
    except ImportError as exc:
        return PortBinding(
            port=port,
            target=target,
            bound=False,
            detail=f"consumer module missing ({type(exc).__name__})",
        )
    except Exception as exc:  # noqa: BLE001 - reported, never silent
        return PortBinding(
            port=port,
            target=target,
            bound=False,
            detail=f"{type(exc).__name__}: {exc}",
        )
    return PortBinding(port=port, target=target, bound=True)


def _consumer_ports() -> Any:
    from importlib import import_module

    return import_module(CONSUMER_PORTS_MODULE)


def _consumer_ingest_error() -> type[Exception]:
    from importlib import import_module

    module = import_module(CONSUMER_INGEST_MODULE)
    return module.IngestError


def resolve_completion_endpoint_port(organization: Any) -> tuple[Any, str]:
    """The completion-endpoint port, exactly as the consumer calls it."""

    from .model_resolution import resolve_completion_endpoint

    return resolve_completion_endpoint(organization)


def make_page_reader_factory() -> Any:
    """A factory whose reader refuses in the consumer's own error type."""

    from .page_reader import page_reader_factory

    def factory(organization: Any) -> Any:
        reader = page_reader_factory(organization)

        def read(url: str) -> str:
            try:
                return reader(url)
            except PageUnavailable as refusal:
                ingest_error = _consumer_ingest_error()
                # ``str(refusal)`` is the sentence the caller shows: the reason text
                # for a failed fetch, or the "not set up" sentence when the reader
                # is switched off.
                raise ingest_error("page_unavailable", str(refusal)) from refusal

        return read

    return factory


def make_private_note_writer() -> Any:
    """The private-note port: ``(organization, user, agent, path, content, grants)``."""

    from .private_notes import write_private_note

    def writer(
        *,
        organization: Any,
        user: Any,
        agent_key: str,
        file_path: str,
        content: str,
        source_grants: Any,
    ) -> str | None:
        return write_private_note(
            organization=organization,
            user=user,
            agent_key=agent_key,
            file_path=file_path,
            content=content,
            source_grants=source_grants,
        )

    return writer


def register_ingestion_ports() -> tuple[PortBinding, ...]:
    """Bind the three Add-Knowledge ports, reporting each one."""

    def _ports() -> Any:
        return _consumer_ports()

    bindings = [
        _binding(
            "completion_endpoint_resolver",
            f"{CONSUMER_PORTS_MODULE}.register_completion_endpoint_resolver",
            lambda: _ports().register_completion_endpoint_resolver(
                resolve_completion_endpoint_port
            ),
        ),
        _binding(
            "page_reader_factory",
            f"{CONSUMER_PORTS_MODULE}.register_page_reader_factory",
            lambda: _ports().register_page_reader_factory(make_page_reader_factory()),
        ),
        _binding(
            "private_note_writer",
            f"{CONSUMER_PORTS_MODULE}.register_private_note_writer",
            lambda: _ports().register_private_note_writer(make_private_note_writer()),
        ),
    ]
    return tuple(bindings)


def register_dreaming_ports() -> tuple[PortBinding, ...]:
    """Bind the dreaming loader, computer and phraser, reporting each one."""

    from .dreaming_config import read_dreaming_settings
    from .dreaming_handlers import compute_from_reads, load_reads, phrase

    def _module() -> Any:
        from importlib import import_module

        return import_module(CONSUMER_DREAMING_MODULE)

    bindings = [
        _binding(
            "dreaming_providers",
            f"{CONSUMER_DREAMING_MODULE}.register_dreaming_providers",
            lambda: _module().register_dreaming_providers(
                loader=load_reads, computer=compute_from_reads
            ),
        ),
    ]

    def _register_phraser() -> None:
        settings = read_dreaming_settings()
        module = _module()
        module.register_page_phraser(phrase if settings.phraser_enabled else None)

    bindings.append(
        _binding(
            "dreaming_page_phraser",
            f"{CONSUMER_DREAMING_MODULE}.register_page_phraser",
            _register_phraser,
        )
    )
    return tuple(bindings)


def register_all(*, include_ingestion: bool = True, include_dreaming: bool = True) -> RegistrationReport:
    """Bind everything this app supplies, then log the report once."""

    bindings: list[PortBinding] = []
    if include_ingestion:
        bindings.extend(register_ingestion_ports())
    if include_dreaming:
        bindings.extend(register_dreaming_ports())
    report = RegistrationReport(bindings=tuple(bindings))
    if report.missing:
        logger.warning("binah provider ports: %s", report.summary())
    else:
        logger.info("binah provider ports: %s", report.summary())
    return report


__all__ = [
    "CONSUMER_DREAMING_MODULE",
    "CONSUMER_INGEST_MODULE",
    "CONSUMER_PORTS_MODULE",
    "PortBinding",
    "RESIDUALS",
    "RegistrationReport",
    "make_page_reader_factory",
    "make_private_note_writer",
    "register_all",
    "register_dreaming_ports",
    "register_ingestion_ports",
    "resolve_completion_endpoint_port",
]
