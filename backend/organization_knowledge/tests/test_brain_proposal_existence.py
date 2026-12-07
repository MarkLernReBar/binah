"""Pure rules for the lens-aware proposal existence projection.

The governed decision is pure: candidates in, one closed result out. These tests
cover the states the caller must be able to tell apart -- an unaccepted proposal
inside the lens, nothing at all, and something that may exist but must not be
revealed -- without touching a database. The database adapter that materializes
candidates is covered separately by ``test_brain_proposal_existence_db.py``.
"""

from __future__ import annotations

import json
import uuid

import pytest

from organization_knowledge import brain_review
from organization_knowledge.brain_proposal_existence import (
    ACCEPTANCE_ROLE,
    ACCEPTANCE_ROUTE,
    MAX_SUMMARY_CHARS,
    ProposalCandidate,
    decide_proposal_existence,
)
from organization_knowledge.services import (
    READ_PERMISSION,
    KnowledgeAuthorizationError,
    KnowledgeRequestContext,
)


@pytest.fixture(autouse=True)
def enable_db_access_for_all_tests():
    """These cases are pure; override the backend-wide database autouse fixture."""

    yield


def _lens(
    *,
    include: dict[str, list[str]] | None = None,
    exclude: dict[str, list[str]] | None = None,
    inherit_unscoped: bool = True,
    sources: dict | None = None,
) -> dict:
    return {
        "schema_version": "context-profile-lens.v1",
        "dimensions": {
            "include": include or {},
            "exclude": exclude or {},
            "inherit_unscoped": inherit_unscoped,
        },
        "sources": sources
        or {"eligible": [], "required": [], "suppressed": [], "weights": {}},
        "conflicts": {"on_unresolved": "return_partial", "precedence": ["freshness", "weight"]},
    }


def _page(title="Acme", *, page_type="company", folder="", sources=("doc:board-deck",), **kwargs):
    return ProposalCandidate(
        kind=kwargs.pop("kind", "page"),
        page_type=page_type,
        title=title,
        folder=folder,
        source_refs=frozenset(sources),
        pending_claim_count=kwargs.pop("pending_claim_count", 1),
        **kwargs,
    )


def test_accepted_only_material_is_not_reported_as_proposed():
    """Nothing unaccepted means ``none``; the caller reports accepted itself."""

    result = decide_proposal_existence(proposals=[], lens=_lens())

    assert result == {"schema_version": "brain-proposal-existence.v1", "status": "none"}
    assert result["status"] != "proposed_only"


def test_proposed_only_inside_lens_returns_bounded_summary_and_admin_role():
    result = decide_proposal_existence(
        proposals=[_page("Acme", pending_claim_count=2)],
        lens=_lens(),
    )

    assert result["status"] == "proposed_only"
    assert result["proposal_kind"] == "page"
    assert result["proposal_count"] == 1
    assert "Acme" in result["summary"]
    assert "with 2 proposed claims" in result["summary"]
    assert "Nothing has been accepted yet" in result["summary"]
    assert len(result["summary"]) <= MAX_SUMMARY_CHARS
    assert result["can_accept"] == {
        "role": ACCEPTANCE_ROLE,
        "role_keys": ["admin", "superadmin"],
        "route": ACCEPTANCE_ROUTE,
    }


def test_proposed_outside_lens_is_not_visible_and_leaks_nothing():
    result = decide_proposal_existence(
        proposals=[_page("Secret Acquisition", page_type="company")],
        lens=_lens(include={"page_type": ["concept"]}),
    )

    assert result == {"schema_version": "brain-proposal-existence.v1", "status": "not_visible"}
    encoded = json.dumps(result)
    assert "Secret Acquisition" not in encoded
    assert "summary" not in result


def test_proposal_outside_lens_by_folder_is_not_visible():
    result = decide_proposal_existence(
        proposals=[_page("Acme", folder="restricted")],
        lens=_lens(exclude={"folder": ["restricted"]}),
    )

    assert result["status"] == "not_visible"
    assert "Acme" not in json.dumps(result)


def test_suppressed_source_is_not_visible_but_eligible_source_is():
    suppressed = _lens(
        sources={"eligible": [], "required": [], "suppressed": ["source_type:hubspot"], "weights": {}}
    )
    eligible = _lens(
        sources={"eligible": ["source_type:hubspot"], "required": [], "suppressed": [], "weights": {}}
    )
    proposal = _page("Acme", sources=("hubspot:123",))

    assert decide_proposal_existence(proposals=[proposal], lens=suppressed)["status"] == "not_visible"
    assert decide_proposal_existence(proposals=[proposal], lens=eligible)["status"] == "proposed_only"


def test_required_source_missing_and_zero_weight_are_not_visible():
    required = _lens(
        sources={"eligible": [], "required": ["source_type:hubspot"], "suppressed": [], "weights": {}}
    )
    zero_weight = _lens(
        sources={"eligible": [], "required": [], "suppressed": [], "weights": {"source_type:doc": 0}}
    )
    proposal = _page("Acme", sources=("doc:board-deck",))

    assert decide_proposal_existence(proposals=[proposal], lens=required)["status"] == "not_visible"
    assert decide_proposal_existence(proposals=[proposal], lens=zero_weight)["status"] == "not_visible"


def test_nothing_at_all_is_none():
    result = decide_proposal_existence(proposals=[], lens=_lens())

    assert result == {"schema_version": "brain-proposal-existence.v1", "status": "none"}


def test_an_actor_without_org_admin_cannot_accept_and_result_names_the_role():
    result = decide_proposal_existence(proposals=[_page("Acme")], lens=_lens())

    assert result["status"] == "proposed_only"
    assert result["can_accept"]["role"] == ACCEPTANCE_ROLE
    assert "person" not in json.dumps(result["can_accept"]).lower()


def test_the_accept_gate_itself_refuses_a_non_admin_role():
    """The role this projection names is the role ``accept`` actually requires."""

    context = KnowledgeRequestContext._build(
        organization=uuid.uuid4(),
        actor_id="user:55555555",
        permission_scope=(READ_PERMISSION,),
        purpose="Prove the review role gate without a database.",
        request_id=f"proposal-existence:{uuid.uuid4()}",
    )

    brain_review._require_reviewer(context, "admin")
    for role in ("member", "viewer", "", None, "nonsense"):
        with pytest.raises(KnowledgeAuthorizationError):
            brain_review._require_reviewer(context, role)
    for actor in ("system:agent", "aria:copilot", "agent:researcher"):
        agent = KnowledgeRequestContext._build(
            organization=uuid.uuid4(),
            actor_id=actor,
            permission_scope=(READ_PERMISSION,),
            purpose="Prove the review person gate without a database.",
            request_id=f"proposal-existence:{uuid.uuid4()}",
        )
        with pytest.raises(KnowledgeAuthorizationError):
            brain_review._require_reviewer(agent, "admin")


def test_a_missing_or_unresolved_lens_never_reveals_the_proposal():
    result = decide_proposal_existence(proposals=[_page("Secret Acquisition")], lens=None)

    assert result["status"] == "not_visible"
    assert "Secret Acquisition" not in json.dumps(result)


def test_a_proposal_whose_summary_cannot_be_built_is_not_none():
    result = decide_proposal_existence(
        proposals=[_page(title="")],
        lens=_lens(),
    )

    assert result["status"] == "not_visible"


def test_a_proposal_on_an_invisible_accepted_base_is_not_visible():
    result = decide_proposal_existence(
        proposals=[_page("Acme", accepted_base_visible=False)],
        lens=_lens(),
    )

    assert result["status"] == "not_visible"
    assert "Acme" not in json.dumps(result)


def test_a_claim_summary_names_the_page_and_not_the_proposed_claim_text():
    result = decide_proposal_existence(
        proposals=[_page("Acme", kind="claim", pending_claim_count=0)],
        lens=_lens(),
    )

    assert result["status"] == "proposed_only"
    assert result["proposal_kind"] == "claim"
    assert result["summary"] == 'A proposed claim on "Acme" is waiting for review. Nothing has been accepted yet.'


def test_a_very_long_title_is_bounded():
    result = decide_proposal_existence(
        proposals=[_page("A" * 600, pending_claim_count=0)],
        lens=_lens(),
    )

    assert result["status"] == "proposed_only"
    assert len(result["summary"]) <= MAX_SUMMARY_CHARS
