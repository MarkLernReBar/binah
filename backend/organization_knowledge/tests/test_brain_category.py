"""Local model transports and real source text for the Add Knowledge filing decision."""
import json
from unittest.mock import Mock

import httpx
import pytest

from organization_knowledge import brain_category, brain_suggest, judgment


@pytest.fixture(autouse=True)
def enable_db_access_for_all_tests():
    yield


@pytest.mark.parametrize(("choice", "mass", "status"), [
    ("products", 0.97, "suggested"),
    ("products", 0.54, "review"),
    ("manual_review", 0.98, "review"),
    ("outside-catalog", 1.0, "unavailable"),
])
def test_only_a_supported_category_with_sufficient_mass_changes_placement(monkeypatch, settings, choice, mass, status):
    settings.JEV_DECISIONS_API_KEY = "synthetic"
    calls = []
    def respond(request):
        payload = json.loads(request.content)
        calls.append(payload)
        answer = {"type": "choice", "choice": choice, "probabilities": {choice: mass}, "confidence": 1.0}
        return httpx.Response(200, json={"model": "fixture-decision", "answers": {"category": answer}})

    client = judgment.JudgmentClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(judgment, "CLIENT", client)
    statement = "A renewal must be escalated before the cutoff."
    result = brain_suggest.suggest(text=statement, organization_id="workspace-a")
    assert len(calls) == 1
    assert calls[0]["state"]["statement"] == statement
    assert set(calls[0]["questions"]["category"]["criteria"]) == set(brain_suggest.CATEGORY_LABELS) | {"manual_review"}
    assert result.category_decision.status == status
    assert result.category_decision.model == "fixture-decision"
    if status == "suggested":
        assert result.category == result.folder == choice
        assert result.category_decision.probability == mass
    else:
        assert result.category == brain_suggest.suggest(text=statement).category


def test_disabled_decision_service_and_private_input(monkeypatch, settings):
    settings.JEV_DECISIONS_API_KEY = ""
    monkeypatch.delenv("JEV_DECISIONS_API_KEY", raising=False)
    shared = brain_suggest.suggest(text="We must log deliveries by noon.", organization_id="workspace-a")
    assert shared.category_decision == brain_category.CategoryDecision("unavailable", skip_reason="unconfigured")
    judge = Mock(side_effect=AssertionError("A private preference reached the filing judge"))
    monkeypatch.setattr(brain_suggest, "choose_category", judge)
    private = brain_suggest.suggest(text="I prefer short updates.", organization_id="workspace-a")
    assert private.category_decision is None and private.scope == "personal"
    judge.assert_not_called()


@pytest.mark.parametrize(("excerpt", "expected", "source"), [
    ("refunds are available", "Only after approval, refunds are available.", "workspace_model"),
    ("Refunds are always available.", "The team must log each case.", "source_sentence"),
    ("The team must not log each case.", "The team must log each case.", "source_sentence"),
])
def test_extraction_keeps_the_source_sentence_and_its_qualifier(excerpt, expected, source):
    text = "The team must log each case. Only after approval, refunds are available."
    def extract(_system, _prompt):
        return json.dumps({"statement": excerpt})
    result = brain_suggest.suggest(text=text, completion=extract)
    assert (result.statement, result.statement_source) == (expected, source)


def test_malformed_replacement_ids_cannot_interrupt_extraction():
    statement = "Friday deliveries must be recorded by noon."
    result = brain_suggest.suggest(
        text=statement, completion=lambda *_: json.dumps({"statement": statement, "replaces": 12}),
    )
    assert result.statement == statement and result.replaces == []
