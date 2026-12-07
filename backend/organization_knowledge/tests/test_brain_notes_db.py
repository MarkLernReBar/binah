"""DB-backed proofs for shared notes, page provenance, native-page neighbours and
the maintenance-decision admin guard."""

from __future__ import annotations

import uuid

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from organization_knowledge import brain_links, brain_notes
from organization_knowledge.maintenance_review import decide_open_maintenance_proposal
from organization_knowledge.models import BrainClaim, BrainLink, BrainPage
from organization_knowledge.page_provenance import page_provenance
from organization_knowledge.services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
)
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Organization

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.override_settings(TENANT_RLS_ENABLED=True),
]


@pytest.fixture
def org():
    organization = Organization.objects.create(
        name="Brain Notes", slug=f"brain-notes-{uuid.uuid4().hex[:8]}"
    )
    set_current_organization_id(str(organization.id))
    yield organization
    clear_current_organization()


def _context(org):
    return KnowledgeRequestContext._build(
        organization=org,
        actor_id="system:brain-agent",
        permission_scope=(WRITE_PERMISSION, READ_PERMISSION),
        purpose="Exercise shared notes.",
        request_id=f"brain-notes:{uuid.uuid4()}",
    )


def _accepted_page(org, slug, title):
    return BrainPage.all_objects.create(
        organization=org,
        slug=slug,
        title=title,
        body="",
        page_type="concept",
        author_kind="agent",
        status=BrainPage.Status.ACCEPTED,
        as_of=timezone.now(),
    )


def test_propose_shared_page_is_proposed_with_one_filing_line(org):
    result = brain_notes.propose_shared_page(
        _context(org),
        owner="user:7",
        title="Reply SLA",
        text="Reply to inbound leads within one hour.",
        category="Customers and ICP",
        source_ref="note:test",
    )
    assert result["status"] == "proposed"
    assert result["proposed_by"] == "user:7"
    page = BrainPage.all_objects.get(organization=org, slug=result["slug"])
    assert page.status != BrainPage.Status.ACCEPTED
    assert page.body.count("Filed under") == 1
    claim = BrainClaim.all_objects.get(organization=org, page=page)
    assert "Filed under" not in claim.text
    assert claim.source_ref == "note:test"


def test_propose_shared_page_refuses_empty_note(org):
    with pytest.raises(KnowledgeServiceError):
        brain_notes.propose_shared_page(
            _context(org), owner="user:7", title="", text="x", category="", source_ref="s"
        )


def test_page_provenance_reads_owner_and_source_of_a_native_page(org):
    page = _accepted_page(org, "sla", "SLA")
    page.author_ref = "user:7"
    page.save(update_fields=["author_ref"])
    BrainClaim.all_objects.create(
        organization=org,
        page=page,
        text="One hour.",
        source_ref="doc:playbook",
        observed_at=timezone.now(),
        status=BrainClaim.Status.ACCEPTED,
    )
    result = page_provenance(_context(org), f"brain:{page.id}")
    assert result["source"] == "doc:playbook"
    assert result["saved_at"]


def test_page_provenance_refuses_unknown_and_malformed_keys(org):
    with pytest.raises(KnowledgeNotFound):
        page_provenance(_context(org), f"brain:{uuid.uuid4()}")
    with pytest.raises(KnowledgeNotFound):
        page_provenance(_context(org), "brain:not-a-uuid")
    with pytest.raises(KnowledgeNotFound):
        page_provenance(_context(org), "other:thing")


def test_brain_page_neighbors_lists_both_directions_and_skips_unaccepted(org):
    a = _accepted_page(org, "a", "Alpha")
    b = _accepted_page(org, "b", "Beta")
    c = _accepted_page(org, "c", "Gamma")
    draft = _accepted_page(org, "d", "Draft")
    BrainPage.all_objects.filter(id=draft.id).update(status=BrainPage.Status.PROPOSED)
    for source, target in ((a, b), (c, a), (a, draft)):
        BrainLink.all_objects.create(
            organization=org, source_page=source, target_page=target, anchor_text=target.title
        )
    result = brain_links.brain_page_neighbors(_context(org), f"brain:{a.id}")
    seen = {(n.label, n.direction) for n in result.neighbors}
    assert seen == {("Beta", "outgoing"), ("Gamma", "incoming")}


def test_decide_maintenance_proposal_refuses_a_non_admin(org):
    user = get_user_model().objects.create_user(
        username=f"member-{uuid.uuid4().hex[:6]}", password=uuid.uuid4().hex
    )
    with pytest.raises(KnowledgeServiceError, match="organization-admin"):
        decide_open_maintenance_proposal(
            _context(org),
            organization=org,
            user=user,
            item_ref="maintenance:x",
            decision="reject",
            reason="not needed",
        )
