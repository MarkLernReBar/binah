"""The installed Finder route reads the selected workspace profile and real accepted pages."""
import pytest

from context_profiles.provisioning import ensure_default_context_profile
from knowledge_assistant.finder import PROVES_JUDGED
from organization_knowledge import brain_finder
from organization_knowledge.judgment import (
    DECISION_OK, SKIP_UNCONFIGURED, ChoiceAnswer, JudgmentDecision, JudgmentResponse, NoulAnswer,
)
from .conftest import seed_accepted_page, sign_in


class LocalJudge:
    def __init__(self, configured):
        self.configured = configured
        self.titles = []

    def decide_with_status(self, *, organization_id, state, questions, deadline=None):
        candidates = state["candidates"]
        self.titles.extend(row["title"] for row in candidates)
        if not self.configured:
            return JudgmentDecision(None, SKIP_UNCONFIGURED)
        answers = {row["id"]: NoulAnswer(type="noul", noul=0.95) for row in candidates}
        if "best" in questions:
            first = candidates[0]["id"]
            answers["best"] = ChoiceAnswer(type="choice", choice=first, confidence=1.0,
                                          probabilities={row["id"]: float(row["id"] == first) for row in candidates})
        return JudgmentDecision(JudgmentResponse(model="local-test", answers=answers), DECISION_OK)


@pytest.mark.django_db
@pytest.mark.parametrize("configured", [True, False])
def test_finder_reads_and_cites_only_this_workspaces_pages(
    client, org_member, org_admin, write_context, monkeypatch, configured,
):
    org, user, *_ = org_member
    other, other_user, *_ = org_admin
    ensure_default_context_profile(organization=org)
    ensure_default_context_profile(organization=other)
    page = seed_accepted_page(context=write_context, title="Renewal cutoff",
                              statement="The renewal cutoff is Friday.")
    judge = LocalJudge(configured)
    monkeypatch.setattr(brain_finder, "CLIENT", judge)
    sign_in(client, username=user.username)
    body = {"conversation_id": "local-finder", "question": "renewal cutoff"}
    result = client.post("/api/assistant/finder/", body, content_type="application/json")
    assert result.status_code == 200, result.content
    answer = result.json()
    assert answer["receipt"]["kind"] == "finder"
    assert answer["finder"]["judge"]["status"] == ("judged" if configured else "unjudged")
    assert any(c["page_id"] == str(page.pk) for c in answer["finder"]["citations"])
    assert (PROVES_JUDGED in answer["finder"]["proves"]) == configured
    assert "Renewal cutoff" in judge.titles
    client.logout()
    sign_in(client, username=other_user.username)
    foreign = client.post("/api/assistant/finder/", body, content_type="application/json")
    assert foreign.status_code == 200
    assert foreign.json()["finder"]["entries"] == []


@pytest.mark.django_db
def test_partial_recall_keeps_its_status_when_fallback_finds_a_page(
    client, org_member, write_context, monkeypatch,
):
    from time import monotonic

    org, user, *_ = org_member
    ensure_default_context_profile(organization=org)
    page = seed_accepted_page(context=write_context, title="Renewal cutoff",
                              statement="The renewal cutoff is Friday.")
    partial = brain_finder.FinderRecall(matched=2, authorized=0, word_ranked=0, complete=False,
                                       stopped="time_budget", leg_ms=0, latency_ms=2000)
    monkeypatch.setattr(brain_finder, "_recall", lambda *args, **kwargs: ([], partial, monotonic()))
    sign_in(client, username=user.username)
    response = client.post("/api/assistant/finder/",
                           {"conversation_id": "partial-finder", "question": "renewal cutoff"},
                           content_type="application/json")
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["receipt"]["status"] == "truncated"
    assert body["finder"]["recall"]["stopped"] == "time_budget"
    assert body["finder"]["recall"]["matched"] == 2
    assert [c["page_id"] for c in body["finder"]["citations"]] == [str(page.pk)]
