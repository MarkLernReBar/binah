"""Brain revision semantics (S4): reasons, revision-linked claims, newest-first
history, edit proposals, restore and diff. Regression tests for audit GAP 16-19.
"""

from __future__ import annotations

import uuid

import pytest
from django.db import DEFAULT_DB_ALIAS
from django.utils import timezone

from organization_knowledge import brain_proposal_preview, brain_reads, brain_review
from organization_knowledge.brain_review import BrainReviewConflict
from organization_knowledge.models import (
    BrainPage,
    BrainPageEdit,
    BrainPageRevision,
    BrainReviewDecision,
)
from organization_knowledge.services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeAuthorizationError,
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


def _mkorg(label):
    return Organization.objects.create(name=label, slug=f"{label}-{uuid.uuid4().hex[:8]}")


@pytest.fixture
def org():
    organization = _mkorg("brain-rev")
    set_current_organization_id(str(organization.id))
    yield organization
    clear_current_organization()


def _ctx(org, actor="user:11111111"):
    return KnowledgeRequestContext._build(
        organization=org,
        actor_id=actor,
        permission_scope=(WRITE_PERMISSION, READ_PERMISSION),
        purpose="Exercise Brain revision semantics.",
        request_id=f"brain-rev:{uuid.uuid4()}",
    )


AGENT = "aria:writer"


def _accepted_page(org, slug="p", body="line one\nline two", claims=()):
    brain_review.propose_page(
        _ctx(org, AGENT), page_type="concept", title="T", slug=slug, body=body,
        as_of=timezone.now(), claims=claims,
    )
    queue = brain_review.review_queue(_ctx(org))
    page_id = next(p["page_id"] for p in queue["pages"] if p["slug"] == slug)
    _preview_then_accept(_ctx(org), page_id=page_id, reviewer_role="admin")
    return page_id


def _preview_then_accept(context, **selection):
    preview = brain_review.proposal_preview(context, **selection)
    return brain_review.accept(
        context,
        **selection,
        preview_token=preview["preview_token"],
        base_version=preview["base"]["version"],
    )


def test_gap16_revision_has_reason_and_edit_path_exists(org):
    assert "reason" in {f.name for f in BrainPageRevision._meta.get_fields()}
    page_id = _accepted_page(org)
    brain_review.propose_page_edit(
        _ctx(org, AGENT), slug="p", title="T2", body="new", reason="fix wording"
    )
    edit = brain_review.pending_edits(_ctx(org))[0]
    _preview_then_accept(_ctx(org), page_id=page_id, edit_id=edit["edit_id"], reviewer_role="admin")
    latest = brain_reads.accepted_page_history(_ctx(org), slug="p")[0]
    assert latest["version"] == 2 and latest["reason"] == "fix wording"
    assert latest["title"] == "T2" and latest["body"] == "new"
    assert brain_reads.read_accepted_page(_ctx(org), slug="p")["body"] == "new"


def test_gap17_history_newest_first_with_restore_and_diff(org):
    page_id = _accepted_page(org)
    brain_review.propose_page_edit(_ctx(org, AGENT), slug="p", title="T", body="line one\nline 2", reason="r")
    edit = brain_review.pending_edits(_ctx(org))[0]
    _preview_then_accept(_ctx(org), page_id=page_id, edit_id=edit["edit_id"], reviewer_role="admin")
    history = brain_reads.accepted_page_history(_ctx(org), slug="p")
    assert [r["version"] for r in history] == [2, 1]

    out = brain_review.restore_revision(_ctx(org), slug="p", version=1, reviewer_role="admin")
    assert out["revision_version"] == 3 and out["restored_from_version"] == 1
    page = brain_reads.read_accepted_page(_ctx(org), slug="p")
    assert page["body"] == "line one\nline two"
    top = brain_reads.accepted_page_history(_ctx(org), slug="p")
    assert [r["version"] for r in top] == [3, 2, 1]
    assert top[0]["reason"] == "restored from version 1"
    assert top[2]["body"] == "line one\nline two"  # old revision untouched

    diff = brain_reads.revision_diff(_ctx(org), slug="p", from_version=1, to_version=2)
    assert "-line two" in diff["body_diff"] and "+line 2" in diff["body_diff"]
    assert diff["title_changed"] is False
    with pytest.raises(KnowledgeNotFound):
        brain_reads.revision_diff(_ctx(org), slug="p", from_version=1, to_version=99)


def test_gap18_claim_rows_name_the_supporting_revision(org):
    now = timezone.now()
    page_id = _accepted_page(
        org, slug="c", claims=[{"text": "c1", "source_ref": "doc:1", "observed_at": now}]
    )
    brain_review.propose_claim(
        _ctx(org, AGENT), slug="c", text="c2", source_ref="doc:2", observed_at=now
    )
    claim_id = brain_review.review_queue(_ctx(org))["claims"][0]["claim_id"]
    _preview_then_accept(_ctx(org), page_id=page_id, claim_id=claim_id, reviewer_role="admin")
    rows = {c["text"]: c for c in brain_reads.read_accepted_page(_ctx(org), slug="c")["claims"]}
    assert rows["c1"]["revision_version"] == 1
    assert rows["c2"]["revision_version"] == 2
    decision = BrainReviewDecision.objects.for_organization(org.id).get(claim_id=claim_id)
    assert rows["c2"]["revision_id"] == str(decision.revision_id)


def test_gap19_history_rows_carry_revision_id_and_reason(org):
    _accepted_page(org, slug="h")
    row = brain_reads.accepted_page_history(_ctx(org), slug="h")[0]
    revision = BrainPageRevision.objects.for_organization(org.id).get(page__slug="h")
    assert row["revision_id"] == str(revision.id)
    assert row["reason"] == ""


def test_an_agent_cannot_accept_or_dismiss_an_edit_and_the_page_is_unchanged(org):
    page_id = _accepted_page(org)
    brain_review.propose_page_edit(_ctx(org, AGENT), slug="p", title="T9", body="x", reason="r")
    edit_id = brain_review.pending_edits(_ctx(org))[0]["edit_id"]
    for call in (brain_review.accept, brain_review.dismiss):
        with pytest.raises(KnowledgeAuthorizationError):
            call(_ctx(org, AGENT), page_id=page_id, edit_id=edit_id)
    with pytest.raises(KnowledgeAuthorizationError):
        brain_review.restore_revision(_ctx(org, "agent:x"), slug="p", version=1, reviewer_role="admin")
    assert brain_reads.read_accepted_page(_ctx(org), slug="p")["title"] == "T"
    assert len(brain_reads.accepted_page_history(_ctx(org), slug="p")) == 1


def test_edit_validation_and_unaccepted_pages_refused(org):
    _accepted_page(org)
    with pytest.raises(KnowledgeServiceError):
        brain_review.propose_page_edit(_ctx(org, AGENT), slug="p", title="T", body="x", reason="  ")
    brain_review.propose_page(
        _ctx(org, AGENT), page_type="concept", title="Q", slug="q", body="b", as_of=timezone.now()
    )
    with pytest.raises(KnowledgeNotFound):
        brain_review.propose_page_edit(_ctx(org, AGENT), slug="q", title="Q", body="x", reason="r")
    with pytest.raises(KnowledgeNotFound):
        brain_review.restore_revision(_ctx(org), slug="q", version=1, reviewer_role="admin")
    with pytest.raises(KnowledgeNotFound):
        brain_review.restore_revision(_ctx(org), slug="p", version=7, reviewer_role="admin")


def test_stale_and_double_decided_edits_conflict(org):
    page_id = _accepted_page(org)
    for body in ("a", "b"):
        brain_review.propose_page_edit(_ctx(org, AGENT), slug="p", title="T", body=body, reason="r")
    first, second = (e["edit_id"] for e in brain_review.pending_edits(_ctx(org)))
    _preview_then_accept(_ctx(org), page_id=page_id, edit_id=first, reviewer_role="admin")
    with pytest.raises(BrainReviewConflict):
        brain_review.accept(_ctx(org), page_id=page_id, edit_id=second, reviewer_role="admin")  # stale base
    with pytest.raises(BrainReviewConflict):
        brain_review.accept(_ctx(org), page_id=page_id, edit_id=first, reviewer_role="admin")  # already decided
    brain_review.dismiss(_ctx(org), page_id=page_id, edit_id=second, reviewer_role="admin")
    assert BrainPageEdit.objects.for_organization(org.id).get(id=second).status == "dismissed"
    assert brain_review.pending_edits(_ctx(org)) == []
    with pytest.raises(KnowledgeServiceError):
        brain_review.accept(_ctx(org), page_id=page_id, edit_id=first, claim_id=uuid.uuid4(), reviewer_role="admin")


def test_tenant_isolation_for_edits_history_and_diff(org):
    page_id = _accepted_page(org)
    brain_review.propose_page_edit(_ctx(org, AGENT), slug="p", title="T", body="x", reason="r")
    other = _mkorg("brain-rev-other")
    set_current_organization_id(str(other.id))
    assert brain_review.pending_edits(_ctx(other)) == []
    with pytest.raises(KnowledgeNotFound):
        brain_reads.accepted_page_history(_ctx(other), slug="p")
    with pytest.raises(KnowledgeNotFound):
        brain_reads.revision_diff(_ctx(other), slug="p", from_version=1, to_version=1)
    with pytest.raises(KnowledgeNotFound):
        brain_review.restore_revision(_ctx(other), slug="p", version=1, reviewer_role="admin")
    with pytest.raises(KnowledgeNotFound):
        brain_review.accept(_ctx(other), page_id=page_id, edit_id=uuid.uuid4(), reviewer_role="admin")
    assert BrainPage.objects.for_organization(other.id).count() == 0


def test_preview_missing_binding_for_claim_edit_and_atomic_rollback(org, monkeypatch):
    from organization_knowledge.models import BrainClaim

    page_id = _accepted_page(org)
    claim = brain_review.propose_claim(
        _ctx(org, AGENT), slug="p", text="new", source_ref="doc:new", observed_at=timezone.now()
    )
    edit = brain_review.propose_page_edit(
        _ctx(org, AGENT), slug="p", title="New", body="new", reason="Improve"
    )
    for selection in ({"claim_id": claim["claim_id"]}, {"edit_id": edit["edit_id"]}):
        with pytest.raises(KnowledgeServiceError, match="complete proposal preview"):
            brain_review.accept(_ctx(org), page_id=page_id, reviewer_role="admin", **selection)
        preview = brain_review.proposal_preview(
            _ctx(org), page_id=page_id, reviewer_role="admin", **selection
        )
        real_write = brain_review._write_revision

        def fail_after_revision(*args, **kwargs):
            real_write(*args, **kwargs)
            raise RuntimeError("injected after revision write")

        with monkeypatch.context() as patch:
            patch.setattr(brain_review, "_write_revision", fail_after_revision)
            with pytest.raises(RuntimeError, match="injected"):
                brain_review.accept(
                    _ctx(org),
                    page_id=page_id,
                    reviewer_role="admin",
                    **selection,
                    preview_token=preview["preview_token"],
                    base_version=1,
                )
        assert BrainPageRevision.objects.for_organization(org.id).count() == 1
        assert BrainReviewDecision.objects.for_organization(org.id).count() == 1
        assert (
            BrainPage.objects.for_organization(org.id).get(id=page_id).body == "line one\nline two"
        )
        assert (
            BrainClaim.objects.for_organization(org.id).get(id=claim["claim_id"]).status
            == "proposed"
        )
        pending = BrainPageEdit.objects.for_organization(org.id).get(id=edit["edit_id"])
        assert pending.status == "proposed" and pending.revision_id is None

    creation = brain_review.propose_page(
        _ctx(org, AGENT),
        page_type="concept",
        title="new",
        slug="rollback-new",
        body="unchanged",
        as_of=timezone.now(),
    )
    preview = brain_review.proposal_preview(
        _ctx(org), page_id=creation["page_id"], reviewer_role="admin"
    )
    with monkeypatch.context() as patch:
        patch.setattr(brain_review, "_write_revision", fail_after_revision)
        with pytest.raises(RuntimeError, match="injected"):
            brain_review.accept(
                _ctx(org),
                page_id=creation["page_id"],
                reviewer_role="admin",
                preview_token=preview["preview_token"],
                base_version=0,
            )
    assert (
        BrainPage.objects.for_organization(org.id).get(id=creation["page_id"]).status == "proposed"
    )
    assert BrainPageRevision.objects.for_organization(org.id).count() == 1
    assert BrainReviewDecision.objects.for_organization(org.id).count() == 1


@pytest.mark.acceptance
def test_preview_exact_base_drift_proposal_changes_and_restore_invalidate(org):
    from organization_knowledge.models import BrainClaim

    page_id = _accepted_page(
        org, claims=[{"text": "accepted", "source_ref": "doc:1", "observed_at": timezone.now()}]
    )
    edit = brain_review.propose_page_edit(
        _ctx(org, AGENT), slug="p", title="Ω", body="line one\r\nline two\n", reason="exact reason"
    )
    selection = {"page_id": page_id, "edit_id": edit["edit_id"], "reviewer_role": "admin"}
    preview = brain_review.proposal_preview(_ctx(org), **selection)
    assert preview["base"]["version"] == 1
    assert preview["base"]["content"]["body"] == "line one\nline two"
    assert preview["diff"]["body_changed"] and preview["diff"]["title_changed"]
    assert preview["proposed"]["claims"] == preview["base"]["content"]["claims"]
    for model, identity, field, value in [
        (BrainPage, page_id, "body", "drift"),
        (BrainClaim, preview["proposed"]["claims"][0]["claim_id"], "text", "drift"),
        (BrainPageEdit, edit["edit_id"], "body", "drift"),
        (BrainPageEdit, edit["edit_id"], "reason", "other reason"),
        (BrainPageEdit, edit["edit_id"], "updated_at", timezone.now()),
    ]:
        row = model.objects.for_organization(org.id).get(id=identity)
        original = getattr(row, field)
        model.objects.for_organization(org.id).filter(id=identity).update(**{field: value})
        with pytest.raises(BrainReviewConflict):
            brain_review.accept(
                _ctx(org), **selection, preview_token=preview["preview_token"], base_version=1
            )
        model.objects.for_organization(org.id).filter(id=identity).update(**{field: original})
    assert BrainPageRevision.objects.for_organization(org.id).count() == 1
    brain_review.restore_revision(_ctx(org), slug="p", version=1, reviewer_role="admin")
    with pytest.raises(BrainReviewConflict):
        brain_review.accept(
            _ctx(org), **selection, preview_token=preview["preview_token"], base_version=1
        )
    assert BrainPageRevision.objects.for_organization(org.id).count() == 2

    for title, body, title_changed, body_changed in [
        ("Title only", "line one\nline two", True, False),
        ("Title only", "body only", False, True),
        ("Title only", "body only\n", False, True),
    ]:
        edit = brain_review.propose_page_edit(
            _ctx(org, AGENT), slug="p", title=title, body=body, reason="Exact bytes"
        )
        selection = {"page_id": page_id, "edit_id": edit["edit_id"], "reviewer_role": "admin"}
        current = brain_review.proposal_preview(_ctx(org), **selection)
        assert current["diff"]["title_changed"] is title_changed
        assert current["diff"]["body_changed"] is body_changed
        brain_review.accept(
            _ctx(org),
            **selection,
            preview_token=current["preview_token"],
            base_version=current["base"]["version"],
        )
        assert brain_reads.read_accepted_page(_ctx(org), slug="p")["body"] == body
        with pytest.raises(BrainReviewConflict, match="already decided"):
            brain_review.accept(
                _ctx(org),
                **selection,
                preview_token=current["preview_token"],
                base_version=current["base"]["version"],
            )
    edit = brain_review.propose_page_edit(
        _ctx(org, AGENT), slug="p", title="stale", body="x", reason="r"
    )
    selected_edit = {"page_id": page_id, "edit_id": edit["edit_id"], "reviewer_role": "admin"}
    before_claim = brain_review.proposal_preview(_ctx(org), **selected_edit)
    claim = brain_review.propose_claim(
        _ctx(org, AGENT),
        slug="p",
        text="later claim",
        source_ref="doc:later",
        observed_at=timezone.now(),
    )
    _preview_then_accept(
        _ctx(org), page_id=page_id, claim_id=claim["claim_id"], reviewer_role="admin"
    )
    with pytest.raises(BrainReviewConflict, match="older version"):
        brain_review.accept(
            _ctx(org),
            **selected_edit,
            preview_token=before_claim["preview_token"],
            base_version=before_claim["base"]["version"],
        )


def test_preview_incomplete_base_and_missing_body_are_not_empty(org):
    from types import SimpleNamespace

    now = timezone.now()
    for invalid in (None, 0, {}, []):
        with pytest.raises(BrainReviewConflict):
            brain_review._page_snapshot(
                SimpleNamespace(page_type="concept", title="T", body=invalid, as_of=now), []
            )
    for claims in (
        None,
        {},
        [{"id": str(uuid.uuid4()), "text": "x"}],
        [{"id": "bad", "observed_at": now.isoformat(), "confidence": ""}],
    ):
        with pytest.raises(BrainReviewConflict):
            brain_proposal_preview._frozen_claims(claims)
    duplicate = {
        "id": str(uuid.uuid4()),
        "text": "x",
        "source_ref": "doc:x",
        "observed_at": now.isoformat(),
        "confidence": "",
    }
    with pytest.raises(BrainReviewConflict):
        brain_proposal_preview._frozen_claims([duplicate, duplicate])
    # A stored accepted parent with no immutable revision has no safe base.
    page = BrainPage.objects.create(
        organization=org,
        page_type="concept",
        title="T",
        slug="no-base",
        body="",
        as_of=now,
        author_kind="member",
        status="accepted",
    )
    claim = brain_review.propose_claim(
        _ctx(org, AGENT), slug="no-base", text="x", source_ref="doc:x", observed_at=now
    )
    for operation in (brain_review.proposal_preview, brain_review.accept):
        with pytest.raises(BrainReviewConflict, match="preview is incomplete"):
            operation(_ctx(org), page_id=page.id, claim_id=claim["claim_id"], reviewer_role="admin")
    # Malformed immutable claim JSON must not be repaired from current rows.
    BrainPageRevision.objects.create(
        organization=org,
        page=page,
        version=1,
        page_type="concept",
        title="T",
        body="",
        as_of=now,
        claims=[{"id": claim["claim_id"], "text": "partial"}],
        accepted_by="user:1",
    )
    with pytest.raises(BrainReviewConflict):
        brain_review.proposal_preview(
            _ctx(org), page_id=page.id, claim_id=claim["claim_id"], reviewer_role="admin"
        )
    assert BrainReviewDecision.objects.for_organization(org.id).count() == 0


def test_legacy_null_edit_and_revision_remain_reviewable(org):
    from tenancy.rls import tenant_database_unit_if_unbound
    page_id = _accepted_page(org)
    with tenant_database_unit_if_unbound(str(org.id), using=DEFAULT_DB_ALIAS):
        page = BrainPage.objects.for_organization(org.id).get(id=page_id)
        legacy = BrainPageRevision.objects.create(
            organization=org, page=page, version=2, page_type=page.page_type,
            title=page.title, body=page.body, as_of=page.as_of, claims=[],
            accepted_by="user:legacy", source_state=None,
        )
        edit = BrainPageEdit.objects.create(
            organization=org, page=page, title="Legacy edit", body="Legacy text",
            reason="Ordinary text correction", proposed_by=AGENT, base_version=2,
        )
    preview = brain_review.proposal_preview(_ctx(org), page_id=page_id,
                                            edit_id=edit.id, reviewer_role="admin")
    assert preview["base"]["content"]["source_state"] is None
    _preview_then_accept(_ctx(org), page_id=page_id, edit_id=edit.id, reviewer_role="admin")
    history = brain_reads.accepted_page_history(_ctx(org), slug="p")
    assert history[0]["body"] == "Legacy text"
    assert history[1]["source_state"] is None
    assert history[1]["revision_id"] == str(legacy.id)


@pytest.mark.parametrize("case", ["date_only", "legacy_same_null", "legacy_clear_sources"])
def test_delegated_restore_authorizes_effective_source_before_mutation(org, case):
    from datetime import timedelta
    from organization_knowledge.brain_edit_content import source_state
    from organization_knowledge.tests.wiki_fixture import _make_user
    from tenancy.rls import tenant_database_unit_if_unbound

    owner = _make_user(org, "restore-owner", "user")
    org.settings = {"brain_domain_owners": {"slugs": {"p": [f"user:{owner.id}"]}}}
    org.save(update_fields=["settings"])
    owner_context = _ctx(org, f"user:{owner.id}")
    page_id = _accepted_page(org)
    target_version = 1
    with tenant_database_unit_if_unbound(str(org.id), using=DEFAULT_DB_ALIAS):
        page = BrainPage.objects.for_organization(org.id).get(id=page_id)
        original_source = source_state(page)
        if case.startswith("legacy"):
            target_version = 2
            BrainPageRevision.objects.create(
                organization=org, page=page, version=2, page_type=page.page_type,
                title=page.title, body=page.body, as_of=page.as_of,
                claims=[], accepted_by="user:legacy", source_state=None,
            )
    # Exercise real delegated authority before testing the additional source gate.
    edit = brain_review.propose_page_edit(
        owner_context, slug="p", title="T", body="Updated domain text",
        reason="Domain wording correction", reviewer_role="user",
    )
    _preview_then_accept(owner_context, page_id=page_id, edit_id=edit["edit_id"], reviewer_role="user")
    if case != "legacy_same_null":
        changes = ({"as_of": original_source.as_of + timedelta(days=1)}
                   if case == "date_only" else {"source_refs": ["doc:new-evidence"]})
        edit = brain_review.propose_page_edit(
            _ctx(org, AGENT), slug="p", title="T", body="Updated domain text",
            reason="Source correction", proposed_source_state=original_source.model_copy(update=changes),
        )
        _preview_then_accept(_ctx(org), page_id=page_id, edit_id=edit["edit_id"], reviewer_role="admin")
    before = brain_reads.accepted_page_history(_ctx(org), slug="p")
    with tenant_database_unit_if_unbound(str(org.id), using=DEFAULT_DB_ALIAS):
        page = BrainPage.objects.for_organization(org.id).get(id=page_id)
        before_source = source_state(page)
    if case == "legacy_same_null":
        restored = brain_review.restore_revision(
            owner_context, slug="p", version=target_version, reviewer_role="user",
        )
        after = brain_reads.accepted_page_history(_ctx(org), slug="p")
        assert restored["revision_version"] == before[0]["version"] + 1
        assert after[0]["source_state"] is None
        assert after[0]["body"] == "line one\nline two"
        assert after[1:] == before
    else:
        with pytest.raises(KnowledgeAuthorizationError):
            brain_review.restore_revision(
                owner_context, slug="p", version=target_version, reviewer_role="user",
            )
        assert brain_reads.accepted_page_history(_ctx(org), slug="p") == before
    with tenant_database_unit_if_unbound(str(org.id), using=DEFAULT_DB_ALIAS):
        page.refresh_from_db()
        assert source_state(page) == before_source
        assert page.body == ("line one\nline two" if case == "legacy_same_null" else "Updated domain text")
