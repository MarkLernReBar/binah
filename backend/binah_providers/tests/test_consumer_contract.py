"""The registered callables must match the consumer's *actual* declared ports.

The consumer is another surface's code, so this test reads its source instead of
importing it: importing `organization_knowledge` pulls the whole application
stack, while its port declarations are what this app has to satisfy.

It skips when the consumer source is not beside this app (a standalone checkout
of the provider layer), and fails loudly when the two drift: a protocol
argument this app does not accept, or a registration function it calls that no
longer exists.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from django.test import SimpleTestCase

from binah_providers.dreaming_handlers import compute_from_reads, load_reads, phrase
from binah_providers.registration import (
    CONSUMER_DREAMING_MODULE,
    CONSUMER_INGEST_MODULE,
    CONSUMER_PORTS_MODULE,
    make_page_reader_factory,
    make_private_note_writer,
)

BACKEND = Path(__file__).resolve().parents[2]
ORG_KNOWLEDGE = BACKEND / "organization_knowledge"
PORTS_PATH = ORG_KNOWLEDGE / "ports.py"
DREAMING_PATH = ORG_KNOWLEDGE / "dreaming_providers.py"
INGEST_PATH = ORG_KNOWLEDGE / "brain_ingest.py"


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _class_call_args(tree: ast.Module, class_name: str) -> dict[str, int]:
    """``{argument: kind}`` for a protocol class's ``__call__``."""

    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "__call__":
                    args = item.args
                    kinds: dict[str, int] = {}
                    for argument in args.posonlyargs:
                        kinds[argument.arg] = inspect.Parameter.POSITIONAL_ONLY
                    for argument in args.args:
                        kinds[argument.arg] = (
                            inspect.Parameter.POSITIONAL_OR_KEYWORD
                            if argument.arg != "self"
                            else -1
                        )
                    for argument in args.kwonlyargs:
                        kinds[argument.arg] = inspect.Parameter.KEYWORD_ONLY
                    return {name: kind for name, kind in kinds.items() if kind >= 0}
    raise AssertionError(f"{class_name} with a __call__ was not found")


def _module_function_names(tree: ast.Module) -> set[str]:
    return {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


class PortSurfaceTest(SimpleTestCase):
    def setUp(self) -> None:
        if not (PORTS_PATH.exists() and DREAMING_PATH.exists() and INGEST_PATH.exists()):
            self.skipTest("the consumer's source is not in this checkout")

    def test_the_registration_functions_this_app_calls_exist(self) -> None:
        ports = _module_function_names(_parse(PORTS_PATH))
        for name in (
            "register_completion_endpoint_resolver",
            "register_page_reader_factory",
            "register_private_note_writer",
        ):
            self.assertIn(name, ports, f"{CONSUMER_PORTS_MODULE}.{name} is missing")

        dreaming = _module_function_names(_parse(DREAMING_PATH))
        for name in ("register_dreaming_providers", "register_page_phraser"):
            self.assertIn(name, dreaming, f"{CONSUMER_DREAMING_MODULE}.{name} is missing")

    def test_the_consumer_still_raises_the_ingest_error_this_app_translates(self) -> None:
        tree = _parse(INGEST_PATH)
        classes = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}
        self.assertIn("IngestError", classes, f"{CONSUMER_INGEST_MODULE}.IngestError is missing")

    def test_the_page_reader_factory_answers_a_callable(self) -> None:
        factory = make_page_reader_factory()
        reader = factory(object())
        self.assertTrue(callable(reader))

    def test_the_note_writer_accepts_the_ports_keyword_arguments(self) -> None:
        writer = make_private_note_writer()
        parameters = inspect.signature(writer).parameters
        for name in ("organization", "user", "agent_key", "file_path", "content", "source_grants"):
            self.assertIn(name, parameters)

    def test_the_dreaming_callables_accept_the_declared_protocol_arguments(self) -> None:
        tree = _parse(DREAMING_PATH)
        cases = (
            ("PeriodReadsLoader", load_reads),
            ("ObservationComputer", compute_from_reads),
            ("PagePhraser", phrase),
        )
        for class_name, implementation in cases:
            declared = _class_call_args(tree, class_name)
            accepted = inspect.signature(implementation).parameters
            for name in declared:
                self.assertIn(
                    name,
                    accepted,
                    f"{implementation.__name__} does not accept {class_name}.__call__'s {name!r}",
                )

    def test_the_completion_resolver_returns_an_endpoint_or_a_reason(self) -> None:
        from binah_providers.registration import resolve_completion_endpoint_port

        endpoint, reason = resolve_completion_endpoint_port(object())
        self.assertIsNone(endpoint)
        self.assertIsInstance(reason, str)
        self.assertTrue(reason)
