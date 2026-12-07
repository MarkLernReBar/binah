"""The phraser: strict parsing, a bounded call, and refusals that never invent text."""

from __future__ import annotations

import json
import uuid

from django.test import TestCase

from binah_providers.contracts import PhrasingRequest, PhrasingUnavailableError
from binah_providers.dreaming_config import DreamingSettings
from binah_providers.model_resolution import save_provider_settings
from binah_providers.phraser import extract_phrases_json, phrase_pages

ORG = uuid.uuid4()
PAGES = (
    PhrasingRequest(slug="q3-capacity", title="Q3 capacity", text="Four people are over target."),
    PhrasingRequest(slug="hiring-plan", title="Hiring plan", text="Two hires in Q1."),
)


class FakeTransport:
    def __init__(self, *, status: int = 200, body: str = "{}", error: Exception | None = None):
        self.status = status
        self.body = body
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, url, headers, payload, timeout):  # noqa: ANN001
        self.calls.append(
            {"url": url, "headers": dict(headers), "payload": dict(payload), "timeout": timeout}
        )
        if self.error is not None:
            raise self.error
        return self.status, self.body


def completion_body(content: str) -> str:
    return json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}]})


class ParsingTest(TestCase):
    def test_only_known_slugs_and_strings_survive(self):
        raw = json.dumps(
            {
                "q3-capacity": ["who is over capacity", "  capacity   problems  ", 7, ""],
                "invented-page": ["not mine"],
                "hiring-plan": ["hiring plan q1"],
            }
        )
        parsed = extract_phrases_json(raw, {"q3-capacity", "hiring-plan"})
        self.assertEqual(
            parsed,
            {
                "q3-capacity": ["who is over capacity", "capacity problems"],
                "hiring-plan": ["hiring plan q1"],
            },
        )

    def test_fences_are_tolerated_but_prose_is_not(self):
        parsed = extract_phrases_json(
            'Here you go:\n{"q3-capacity": ["a"]}\nDone.', {"q3-capacity"}
        )
        self.assertEqual(parsed, {"q3-capacity": ["a"]})
        with self.assertRaises(PhrasingUnavailableError):
            extract_phrases_json("no json here", {"q3-capacity"})

    def test_an_empty_answer_is_a_refusal(self):
        with self.assertRaises(PhrasingUnavailableError):
            extract_phrases_json("   ", {"q3-capacity"})

    def test_a_non_object_answer_is_a_refusal(self):
        with self.assertRaises(PhrasingUnavailableError):
            extract_phrases_json('["a"]', {"q3-capacity"})


class PhrasePagesTest(TestCase):
    def setUp(self) -> None:
        save_provider_settings(
            ORG,
            provider="openai",
            model="gpt-5",
            simple_model="gpt-5-mini",
            api_key="sk-test",
            api_base_url="https://models.example/v1",
        )

    def test_the_request_is_bounded_and_uses_the_simple_model(self):
        transport = FakeTransport(
            body=completion_body(json.dumps({"q3-capacity": ["a", "b"]}))
        )
        result = phrase_pages(ORG, PAGES, transport=transport)
        self.assertEqual(result.model_turns, 1)
        self.assertEqual(result.phrases["q3-capacity"], ["a", "b"])
        call = transport.calls[0]
        self.assertEqual(call["url"], "https://models.example/v1/chat/completions")
        self.assertEqual(call["payload"]["model"], "gpt-5-mini")
        self.assertEqual(call["payload"]["temperature"], 0)
        self.assertIn("q3-capacity", call["payload"]["messages"][1]["content"])
        self.assertEqual(call["headers"]["Authorization"], "Bearer sk-test")

    def test_no_pages_makes_no_call(self):
        transport = FakeTransport()
        self.assertEqual(phrase_pages(ORG, (), transport=transport).model_turns, 0)
        self.assertEqual(transport.calls, [])

    def test_a_switched_off_phraser_is_a_refusal(self):
        with self.assertRaises(PhrasingUnavailableError):
            phrase_pages(
                ORG,
                PAGES,
                settings=DreamingSettings(phraser_enabled=False),
                transport=FakeTransport(),
            )

    def test_an_unconfigured_workspace_is_a_refusal(self):
        with self.assertRaises(PhrasingUnavailableError):
            phrase_pages(uuid.uuid4(), PAGES, transport=FakeTransport())

    def test_a_provider_that_cannot_serve_the_request_is_a_refusal(self):
        other = uuid.uuid4()
        save_provider_settings(other, provider="google", model="gemini-3", api_key="key")
        with self.assertRaises(PhrasingUnavailableError):
            phrase_pages(other, PAGES, transport=FakeTransport())

    def test_an_http_error_is_a_refusal(self):
        with self.assertRaises(PhrasingUnavailableError):
            phrase_pages(ORG, PAGES, transport=FakeTransport(status=502))

    def test_a_transport_fault_is_a_refusal(self):
        with self.assertRaises(PhrasingUnavailableError):
            phrase_pages(ORG, PAGES, transport=FakeTransport(error=TimeoutError("slow")))

    def test_a_response_without_choices_is_a_refusal(self):
        with self.assertRaises(PhrasingUnavailableError):
            phrase_pages(ORG, PAGES, transport=FakeTransport(body=json.dumps({"choices": []})))

    def test_unusable_content_is_never_presented_as_phrasing(self):
        transport = FakeTransport(
            body=completion_body(json.dumps({"invented": ["x"]}))
        )
        with self.assertRaises(PhrasingUnavailableError):
            phrase_pages(ORG, PAGES, transport=transport)

    def test_the_timeout_comes_from_settings(self):
        transport = FakeTransport(body=completion_body(json.dumps({"q3-capacity": ["a"]})))
        phrase_pages(
            ORG,
            PAGES,
            settings=DreamingSettings(phraser_timeout_seconds=7.5),
            transport=transport,
        )
        self.assertEqual(transport.calls[0]["timeout"], 7.5)
