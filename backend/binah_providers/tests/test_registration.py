"""Binding to the consumer: every port reported, and refusals translated."""

from __future__ import annotations

import sys
import types
import uuid
from unittest.mock import patch

from django.test import TestCase, override_settings

from binah_providers.contracts import PageUnavailable
from binah_providers.private_notes import read_private_note
from binah_providers.registration import (
    RESIDUALS,
    register_all,
    register_dreaming_ports,
    register_ingestion_ports,
)

ORG = uuid.uuid4()


class FakeIngestError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def consumer_modules(*, with_phraser_registration: bool = True) -> tuple[dict, dict, dict]:
    ports: dict = {}

    ports_module = types.ModuleType("organization_knowledge.ports")
    ports_module.register_completion_endpoint_resolver = (
        lambda fn: ports.__setitem__("completion", fn)
    )
    ports_module.register_page_reader_factory = lambda fn: ports.__setitem__("page_reader", fn)
    ports_module.register_private_note_writer = lambda fn: ports.__setitem__("note_writer", fn)

    ingest_module = types.ModuleType("organization_knowledge.brain_ingest")
    ingest_module.IngestError = FakeIngestError

    dreaming: dict = {}

    dreaming_module = types.ModuleType("organization_knowledge.dreaming_providers")

    def register_dreaming_providers(*, loader, computer) -> None:
        dreaming["loader"] = loader
        dreaming["computer"] = computer

    dreaming_module.register_dreaming_providers = register_dreaming_providers
    if with_phraser_registration:
        dreaming_module.register_page_phraser = lambda fn: dreaming.__setitem__("phraser", fn)

    package = types.ModuleType("organization_knowledge")
    package.__path__ = []  # type: ignore[attr-defined]

    return (
        {
            "organization_knowledge": package,
            "organization_knowledge.ports": ports_module,
            "organization_knowledge.brain_ingest": ingest_module,
            "organization_knowledge.dreaming_providers": dreaming_module,
        },
        ports,
        dreaming,
    )


class RegistrationTest(TestCase):
    def test_every_port_binds_and_is_callable(self):
        modules, ports, dreaming = consumer_modules()
        with patch.dict(sys.modules, modules):
            report = register_all()
        self.assertTrue(report.complete, report.summary())
        self.assertEqual(report.bound_count, 5)
        self.assertEqual(set(ports), {"completion", "page_reader", "note_writer"})
        self.assertEqual(set(dreaming), {"loader", "computer", "phraser"})

        endpoint, reason = ports["completion"](type("O", (), {"id": ORG})())
        self.assertIsNone(endpoint)
        self.assertIn("not switched on", reason)
        self.assertIs(dreaming["loader"].__name__, "load_reads")
        self.assertEqual(dreaming["computer"].__name__, "compute_from_reads")

    def test_a_page_refusal_is_translated_into_the_consumers_error(self):
        modules, ports, _dreaming = consumer_modules()

        def refusing_factory(_organization):
            def read(_url: str) -> str:
                raise PageUnavailable("timeout", "That page took too long to load.")

            return read

        with patch.dict(sys.modules, modules):
            with patch(
                "binah_providers.page_reader.page_reader_factory", refusing_factory
            ):
                report = register_all(include_dreaming=False)
            self.assertTrue(report.complete, report.summary())
            reader = ports["page_reader"](type("O", (), {"id": ORG})())
            with self.assertRaises(FakeIngestError) as caught:
                reader("https://example.com/")
            self.assertEqual(caught.exception.code, "page_unavailable")
            self.assertIn("took too long", str(caught.exception))

    def test_the_note_writer_port_saves_and_reads_back(self):
        modules, ports, _dreaming = consumer_modules()
        with patch.dict(sys.modules, modules):
            register_all(include_dreaming=False)
        user = type("U", (), {"pk": "user-7"})()
        organization = type("O", (), {"id": ORG})()
        error = ports["note_writer"](
            organization=organization,
            user=user,
            agent_key="aria",
            file_path="/notes/one.md",
            content="saved through the port",
            source_grants=[],
        )
        self.assertIsNone(error)
        self.assertTrue(
            read_private_note(
                organization=organization,
                user=user,
                agent_key="aria",
                file_path="/notes/one.md",
            ).found
        )

    @override_settings(
        BINAH_PROVIDERS={
            "secret_key": "",
            "autoregister": False,
            "dreaming": {"phraser_enabled": False},
        }
    )
    def test_a_switched_off_phraser_registers_none(self):
        modules, _ports, dreaming = consumer_modules()
        with patch.dict(sys.modules, modules):
            bindings = register_dreaming_ports()
        self.assertTrue(all(binding.bound for binding in bindings))
        self.assertIsNone(dreaming["phraser"])

    def test_a_missing_consumer_is_reported_not_raised(self):
        with patch.dict(sys.modules, {"organization_knowledge.ports": None}):
            bindings = register_ingestion_ports()
        self.assertEqual(len(bindings), 3)
        self.assertTrue(all(not binding.bound for binding in bindings))
        self.assertTrue(
            all("consumer module missing" in binding.detail for binding in bindings)
        )

    def test_the_report_names_the_residual_adapters(self):
        modules, _ports, _dreaming = consumer_modules()
        with patch.dict(sys.modules, modules):
            report = register_all()
        self.assertEqual(report.residuals, RESIDUALS)
        self.assertEqual(len(report.residuals), 5)
        self.assertIn("bound", report.summary())
