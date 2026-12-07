"""Model assistance: opt-in only, never private text, and honest about falling back.

The HTTP here is a local ``httpx.MockTransport``: the real ``organization_completion``
code path builds the request, the fake transport answers it, and nothing leaves the
process. No paid provider is called and no key is read.
"""

from __future__ import annotations

import json

import httpx
import pytest

from connected_sources import model_assist
from organization_knowledge import brain_suggest, ports


@pytest.fixture()
def organization():
    class Row:
        id = "11111111-1111-1111-1111-111111111111"

    return Row()


def _completion_factory(body: dict, *, record: list | None = None):
    """A completion that answers ``body`` through a real httpx client over a fake socket."""

    def factory():
        from organization_knowledge.ports import CompletionEndpoint

        def handler(request: httpx.Request) -> httpx.Response:
            if record is not None:
                record.append(
                    {
                        "url": str(request.url),
                        "headers": dict(request.headers),
                        "json": json.loads(request.content.decode("utf-8")),
                    }
                )
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(body)}}]})

        transport = httpx.MockTransport(handler)

        def complete(system: str, user: str) -> str:
            client = httpx.Client(transport=transport)
            try:
                response = client.post(
                    "https://api.example.test/v1/chat/completions",
                    headers={"Authorization": "Bearer test-key-not-real"},
                    json={
                        "model": "workspace-model",
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user},
                        ],
                    },
                )
                response.raise_for_status()
                return str(response.json()["choices"][0]["message"]["content"])
            finally:
                client.close()

        return complete, ""

    return factory


@pytest.fixture()
def no_ports():
    saved = dict(ports._PORTS)
    ports._PORTS.clear()
    try:
        yield
    finally:
        ports._PORTS.clear()
        ports._PORTS.update(saved)


def test_without_consent_nothing_is_called_and_nothing_is_sent(organization):
    called: list = []

    def factory():
        called.append("called")
        raise AssertionError("no provider may be consulted without consent")

    classification, budget = model_assist.classify(
        organization=organization,
        text="Deal: Acme renewal closed won, 12000.",
        consented=False,
        budget=model_assist.Budget(remaining=5),
        completion_factory=factory,
    )

    assert classification.engine == "rules"
    assert classification.state == "not_requested"
    assert called == []
    assert budget.remaining == 5


def test_private_text_is_never_sent(organization):
    called: list = []

    def factory():
        called.append("called")
        raise AssertionError("private text must not reach a provider")

    classification, _budget = model_assist.classify(
        organization=organization,
        text="I prefer to sign my emails with just my first name.",
        consented=True,
        budget=model_assist.Budget(remaining=5),
        completion_factory=factory,
    )

    assert classification.engine == "rules"
    assert classification.state == "refused_private"
    assert called == []


def test_an_unspent_budget_is_reported_not_hidden(organization):
    called: list = []

    def factory():
        called.append("called")
        raise AssertionError("a spent budget must not call a provider")

    classification, budget = model_assist.classify(
        organization=organization,
        text="Deal: Acme renewal closed won, 12000.",
        consented=True,
        budget=model_assist.Budget(remaining=0),
        completion_factory=factory,
    )

    assert classification.state == "budget"
    assert classification.engine == "rules"
    assert budget.remaining == 0
    assert called == []


def test_a_model_answer_is_used_and_only_a_grounded_sentence_becomes_the_claim(organization):
    text = "Deal: Acme renewal closed won. Amount: 12000. ACV grew after the pilot."
    body = {
        "category": "customers-and-icp",
        "folder": "won-deals",
        "title": "Acme renewal closed won",
        "statement": "ACV grew after the pilot.",
        "scope": "shared",
        "replaces": [],
        "reason": "It records a won renewal.",
    }
    record: list = []
    classification, budget = model_assist.classify(
        organization=organization,
        text=text,
        consented=True,
        budget=model_assist.Budget(remaining=2),
        completion_factory=_completion_factory(body, record=record),
    )

    assert classification.engine == "model"
    assert classification.state == "used"
    assert classification.category == "customers-and-icp"
    assert classification.statement == "ACV grew after the pilot."
    assert budget.remaining == 1
    # The request really went to the configured endpoint, with the item's text.
    assert record and record[0]["json"]["messages"][1]["content"].find("ACV grew") >= 0


def test_an_ungrounded_model_sentence_is_dropped(organization):
    body = {
        "category": "customers-and-icp",
        "folder": "won-deals",
        "title": "Acme renewal closed won",
        "statement": "Acme is our best customer and always will be.",
        "scope": "shared",
        "replaces": [],
        "reason": "won deal",
    }
    classification, _budget = model_assist.classify(
        organization=organization,
        text="Deal: Acme renewal closed won. Amount: 12000.",
        consented=True,
        budget=model_assist.Budget(remaining=2),
        completion_factory=_completion_factory(body),
    )

    # The model did answer, so the engine is the model's; the claim sentence is not
    # a quote from the source, so nothing ungrounded is carried forward.
    assert classification.engine == "model"
    assert classification.statement == ""
    assert "verifiable" in classification.reason


def test_no_configured_extraction_model_is_reported_as_unavailable(organization, no_ports):
    classification, budget = model_assist.classify(
        organization=organization,
        text="Deal: Acme renewal closed won, 12000.",
        consented=True,
        budget=model_assist.Budget(remaining=2),
        completion_factory=lambda: (None, "Aria's model is not switched on for this workspace."),
    )

    assert classification.engine == "rules"
    assert classification.state == "unavailable"
    assert "not switched on" in classification.reason
    # The shared Jev decision is still consulted for the category, and that is a
    # provider call: the budget records it rather than pretending it was free.
    assert budget.remaining == 1


def test_a_broken_completion_port_degrades_to_rules(organization):
    def factory():
        raise RuntimeError("port exploded")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(brain_suggest, "organization_completion", lambda org: (_ for _ in ()).throw(RuntimeError("x")))
        classification, _budget = model_assist.classify(
            organization=organization,
            text="Deal: Acme renewal closed won, 12000.",
            consented=True,
            budget=model_assist.Budget(remaining=1),
        )

    assert classification.engine == "rules"
    assert classification.state == "unavailable"
