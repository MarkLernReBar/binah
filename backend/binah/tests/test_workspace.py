"""A browser-session acceptance test against real migrations and persisted pages."""
import pytest
from django.test import Client

from users.models import Membership, Organization, User, UserProfile

BRAIN = "/api/v1/organization-knowledge/brain/"
PASSWORD = "local-test-password-2026"


def post(client, url, data):
    return client.post(
        url, data, content_type="application/json",
        HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value,
    )


def sign_in(name, role, organization):
    user = User.objects.create_user(username=name, password=PASSWORD)
    UserProfile.objects.create(user=user, organization=organization, role=role)
    Membership.objects.create(user=user, organization=organization, role=role)
    client = Client(enforce_csrf_checks=True)
    assert client.get("/api/session/").json() == {"authenticated": False}
    response = post(client, "/api/session/login/", {"username": name, "password": PASSWORD})
    assert response.status_code == 200, response.content
    assert response.json()["organization"]["id"] == str(organization.pk)
    assert response.json()["user_id"] == str(user.pk)
    assert client.get("/api/session/").json()["user_id"] == str(user.pk)
    return client


@pytest.mark.django_db(transaction=True)
def test_shared_proposal_requires_review_and_stays_in_its_workspace():
    org = Organization.objects.create(name="Atlas Demo", slug="atlas-demo")
    other = Organization.objects.create(name="Cedar Demo", slug="cedar-demo")
    author = sign_in("test-author", "user", org)
    reviewer = sign_in("test-reviewer", "admin", org)
    outsider = sign_in("other-reviewer", "admin", other)

    title = "Delivery windows"
    body = "Delivery windows are confirmed with the receiving team on Tuesdays."
    proposed = post(author, BRAIN + "knowledge/", {
        "approved": True, "category": "company", "scope": "shared",
        "title": title, "body": body, "statement": body,
        "source_ref": "synthetic:operations-manual", "observed_at": "2026-01-01",
    })
    assert proposed.status_code == 201, proposed.content
    page_url = BRAIN + "pages/delivery-windows/"
    assert author.get(page_url).status_code == 404
    assert author.get(BRAIN + "review-queue/").status_code == 403
    queue = reviewer.get(BRAIN + "review-queue/").json()
    page_id = next(row["page_id"] for row in queue["pages"] if row["slug"] == "delivery-windows")
    assert outsider.get(BRAIN + "review-queue/").json()["pages"] == []
    preview = reviewer.get(BRAIN + "review-queue/preview/", {"page_id": page_id}).json()
    decision = post(reviewer, BRAIN + "review-queue/decision/", {
        "page_id": page_id, "decision": "accept",
        "preview_token": preview["preview_token"], "base_version": preview["base"]["version"],
    })
    assert decision.status_code == 200, decision.content
    assert body in author.get(page_url).json()["body"]
    assert author.get(page_url + "history/").status_code == 200
    assert outsider.get(page_url).status_code == 404
    assert outsider.get(page_url + "history/").status_code == 404
    assert post(author, "/api/session/logout/", {}).status_code == 200
    assert author.get(page_url).status_code in (401, 403)


@pytest.mark.django_db(transaction=True)
def test_bootstrap_creates_one_default_profile_and_a_serving_wiki_index(monkeypatch):
    from django.core.management import call_command
    from context_profiles.models import ContextProfile
    from organization_knowledge.models import KnowledgeGraphSnapshot

    monkeypatch.setenv("BINAH_BOOTSTRAP_PASSWORD", PASSWORD)
    call_command("bootstrap_workspace", org_name="First Workspace", org_slug="first",
                 email="first@example.test", role="admin", no_input=True)
    client = Client(enforce_csrf_checks=True)
    client.get("/api/session/")
    result = post(client, "/api/session/login/", {"username": "first@example.test", "password": PASSWORD})
    assert result.status_code == 200, result.content
    response = client.get("/api/v1/organization-knowledge/wiki/index/")
    assert response.status_code == 200, response.content
    assert response.json()["snapshot_id"]
    org = Organization.objects.get(slug="first")
    call_command("bootstrap_workspace", org_name="First Workspace", org_slug="first",
                 email="second@example.test", role="user", no_input=True)
    assert ContextProfile.all_objects.filter(organization=org, is_default=True, is_active=True).count() == 1
    assert KnowledgeGraphSnapshot.all_objects.filter(organization=org, status="ready").count() == 1


@pytest.mark.django_db(transaction=True)
def test_ingest_classify_publish_and_find_source(monkeypatch, settings):
    import json
    import httpx
    from context_profiles.provisioning import ensure_default_context_profile
    from organization_knowledge import brain_finder, brain_views, judgment

    org = Organization.objects.create(name="Workshop", slug="filing-workshop")
    other = Organization.objects.create(name="Elsewhere", slug="other-workshop")
    author = sign_in("filing-author", "user", org)
    reviewer = sign_in("filing-reviewer", "admin", org)
    outsider = sign_in("filing-outsider", "admin", other)
    for workspace in (org, other):
        ensure_default_context_profile(organization=workspace)

    statement = "The renewal cutoff is Friday at noon."
    source = f"Meeting notes. {statement} Finance sends a confirmation."
    seen = []
    def respond(request):
        data = json.loads(request.content)
        state = data["state"]
        seen.append(state)
        if state["job"] == "knowledge_intake_category":
            assert state["statement"] == statement
            answers = {"category": {"type": "choice", "choice": "playbooks",
                                    "probabilities": {"playbooks": 1.0}, "confidence": 1.0}}
        else:
            assert state["job"] == brain_finder.FINDER_JOB
            answers = {r["id"]: {"type": "noul", "noul": 0.99} for r in state["candidates"]}
            if "best" in data["questions"]:
                first = state["candidates"][0]["id"]
                answers["best"] = {"type": "choice", "choice": first, "probabilities": {first: 1.0}, "confidence": 1.0}
        return httpx.Response(200, json={"model": "fixture-judge", "answers": answers})

    settings.JEV_DECISIONS_API_KEY = "synthetic"
    judge = judgment.JudgmentClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(judgment, "CLIENT", judge)
    monkeypatch.setattr(brain_finder, "CLIENT", judge)
    extraction = json.dumps({"category": "products", "folder": "pricing", "statement": statement})
    monkeypatch.setattr(brain_views, "_completion_for", lambda org: (lambda system, prompt: extraction, ""))
    result = post(author, BRAIN + "knowledge/prepare/", {"mode": "paste", "text": source})
    assert result.status_code == 200, result.content
    prepared = result.json()
    draft = prepared["suggestion"]
    assert draft["statement_source"] == "workspace_model" and draft["statement"] == statement
    assert draft["category_decision"]["model"] == "fixture-judge"
    assert draft["category"] == draft["folder"] == "playbooks"
    # A human can amend the proposed category and choose a folder with a different name.
    category = "client-or-workspace"
    created = post(author, BRAIN + "knowledge/", {
        "approved": True, "category": category, "folder": "renewals", "scope": "shared",
        "title": "Renewal cutoff", "statement": draft["statement"], "body": prepared["source"]["text"],
        "source_ref": prepared["source"]["source_ref"], "observed_at": prepared["source"]["observed_on"],
    })
    assert created.status_code == 201, created.content
    page_id, slug = created.json()["page_id"], created.json()["slug"]
    page_url = BRAIN + f"pages/{slug}/"
    assert author.get(page_url).status_code == 404
    preview = reviewer.get(BRAIN + "review-queue/preview/", {"page_id": page_id}).json()
    accepted = post(reviewer, BRAIN + "review-queue/decision/", {
        "page_id": page_id, "decision": "accept", "preview_token": preview["preview_token"],
        "base_version": preview["base"]["version"],
    })
    assert accepted.status_code == 200, accepted.content
    page = author.get(page_url).json()
    assert (page["category"], page["body"]) == (category, source)
    assert page["claims"][0]["source_ref"] == prepared["source"]["source_ref"]

    query = {"conversation_id": "filing-acceptance", "question": "renewal cutoff"}
    search = post(author, "/api/assistant/finder/", query)
    assert search.status_code == 200, search.content
    result = search.json()["finder"]
    assert result["judge"]["status"] == "judged"
    citation = next(c for c in result["citations"] if c["page_id"] == page_id)
    assert prepared["source"]["source_ref"] in citation["source_refs"]
    assert {s["job"] for s in seen} == {"knowledge_intake_category", brain_finder.FINDER_JOB}
    assert outsider.get(page_url).status_code == 404
    foreign = post(outsider, "/api/assistant/finder/", query)
    assert foreign.status_code == 200 and foreign.json()["finder"]["citations"] == []
