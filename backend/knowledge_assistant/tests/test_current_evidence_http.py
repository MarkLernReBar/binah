"""Current reads must not revive a retired statement from an accepted page body."""
import json

import pytest

from binah.tests.test_workspace import BRAIN, post, sign_in
from context_profiles.provisioning import ensure_default_context_profile
from organization_knowledge import brain_finder
from users.models import Organization
from .test_finder_http import LocalJudge


@pytest.mark.django_db(transaction=True)
def test_retirement_reaches_the_current_answer_and_keeps_the_audit(monkeypatch):
    org = Organization.objects.create(name="Alderport QA", slug="alderport-evidence")
    ensure_default_context_profile(organization=org)
    author = sign_in("evidence-author", "user", org)
    admin = sign_in("evidence-admin", "admin", org)
    viewer = sign_in("evidence-viewer", "viewer", org)

    def create(title, statement, source, **extra):
        proposal = post(author, BRAIN + "knowledge/", {
            "approved": True, "scope": "shared", "category": "company",
            "title": title, "body": statement, "statement": statement,
            "source_ref": source, "observed_at": "2026-11-01", **extra,
        })
        assert proposal.status_code == 201, proposal.content
        p = proposal.json()
        preview = admin.get(BRAIN + "review-queue/preview/", {"page_id": p["page_id"]}).json()
        accepted = post(admin, BRAIN + "review-queue/decision/", {
            "page_id": p["page_id"], "decision": "accept", "preview_token": preview["preview_token"],
            "base_version": preview["base"]["version"],
        })
        assert accepted.status_code == 200, accepted.content
        return p

    def ask(route, client=viewer, **fields):
        response = post(client, "/api/assistant/" + route + "/", {
            "conversation_id": "renewal-contract", **fields,
        })
        assert response.status_code == 200, response.content
        return response.json()

    question = "Alderport annual renewal uplift"
    first = create("Alderport renewal order", "The signed Alderport uplift is 4.25%.", "qa:first")
    first_read = ask("query", question=question, request_id="before-retirement")
    original = first_read["answer"]["citations"][0]
    assert "4.25%" in original["snippet"]
    claim_id = original["claim_ids"][0]
    corrected = create("Alderport renewal correction", "The current Alderport annual renewal uplift is 2.75%.",
                       "qa:correction", supersedes_claim_id=claim_id)
    retired = post(admin, BRAIN + "retirements/decide/", {
        "claim_id": claim_id, "decision": "retire", "reason": "Approved correction",
    })
    assert retired.status_code == 200 and retired.json()["status"] == "retired"

    def verify_current(payload):
        assert "4.25%" not in json.dumps(payload)
        citation = next(c for c in payload["citations"] if c["page_id"] == corrected["page_id"])
        assert any("2.75%" in fact["text"] and fact["source_ref"] == "qa:correction"
                   for fact in citation["facts"])

    verify_current(ask("query", question=question)["answer"])
    verify_current(ask("query", question=question, limit=1)["answer"])

    seen = []
    class InspectJudge(LocalJudge):
        def decide_with_status(self, **kwargs):
            seen.extend(kwargs["state"]["candidates"])
            return super().decide_with_status(**kwargs)
    monkeypatch.setattr(brain_finder, "CLIENT", InspectJudge(True))
    verify_current(ask("finder", question=question)["finder"])
    assert seen and "4.25%" not in json.dumps(seen)

    follow = ask("follow-up", page_id=first["page_id"], previous_answer=original["citation"],
                 message="How did you get this?")
    assert follow["status"] == "entry_points"
    assert follow["pages"][0]["id"] == first["page_id"]
    assert not follow["pages"][0]["claims"] and "4.25%" not in json.dumps(follow)

    replay = ask("query", question=question, request_id="before-retirement")
    assert replay["replayed"] and replay["answer"]["status"] == "entry_points"
    assert "4.25%" not in json.dumps(replay)
    assert replay["receipt"]["receipt_id"] == first_read["receipt"]["receipt_id"]

    history = viewer.get(BRAIN + "pages/" + first["slug"] + "/history/")
    assert history.status_code == 200 and "4.25%" in history.content.decode()
    audit = viewer.get("/api/assistant/receipts/" + first_read["receipt"]["receipt_id"] + "/")
    assert audit.status_code == 200 and audit.json()["view"] == "historical_record"
    assert "4.25%" in audit.content.decode()
