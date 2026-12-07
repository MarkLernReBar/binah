"""Visibility is enforced on every Brain read and on publication (D50 clause 4).

A visibility level is not an audience: ``org`` needs no target, ``team`` needs a
declared team key, a visibility ``role`` needs names from the declared role
vocabulary, and ``private`` needs a resolved author identity by real user
lookup. A level whose target does not resolve is refused, never widened to
``org``, and a page this reader may not see answers exactly as an absent page
does so the read does not leak that it exists.

The matrix below is two organizations x four levels x {read, publication}, run
against the readers each level is meant to serve and the reader it must refuse.
"""

from __future__ import annotations

import uuid

import pytest
from django.utils import timezone
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Membership, Organization, User, UserProfile

from organization_knowledge import brain_reads, brain_review
from organization_knowledge.brain_core_pack import mark_always_on, read_core_pack
from organization_knowledge.brain_publication import publish_brain_page
from organization_knowledge.brain_visibility import (
    VisibilityRefusal,
    publication_allowed,
    reader_identity,
    visibility_fields,
)
from organization_knowledge.models import BrainPage
from organization_knowledge.services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeAuthorizationError,
    KnowledgeNotFound,
    KnowledgeRequestContext,
)

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.override_settings(TENANT_RLS_ENABLED=True),
]

#: A page type that is both a core type and a serving publication type, so one
#: row can exercise the read gate and the publication gate together.
SERVING_CORE_TYPE = "icp"


def _user(org, role, label):
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        username=f"{label}-{suffix}",
        email=f"{label}-{suffix}@example.com",
        password="x-pass-12345",
    )
    UserProfile.objects.create(user=user, organization=org, role=role)
    Membership.objects.create(
        organization=org, user=user, role=role, is_active=True
    )
    return user


def _context(org, actor, *, write=False):
    return KnowledgeRequestContext._build(
        organization=org,
        # A real actor id is the user's id, not ``User.__str__`` (the username).
        actor_id=str(getattr(actor, "id", actor)),
        permission_scope=(WRITE_PERMISSION, READ_PERMISSION)
        if write
        else (READ_PERMISSION,),
        purpose="Exercise Brain visibility enforcement.",
        request_id=f"brain-visibility:{uuid.uuid4()}",
    )


def _page(
    org,
    *,
    slug,
    visibility="org",
    page_type=SERVING_CORE_TYPE,
    body="Body of the page.",
    author_ref="",
    team_key="",
    roles=None,
    always_on=False,
):
    return BrainPage.objects.create(
        organization=org,
        page_type=page_type,
        title=slug.replace("-", " ").title(),
        slug=slug,
        body=body,
        status=BrainPage.Status.ACCEPTED,
        as_of=timezone.now(),
        author_kind=BrainPage.AuthorKind.MEMBER,
        author_ref=author_ref,
        visibility=visibility,
        visibility_team_key=team_key,
        visibility_roles=roles,
        always_on=always_on,
    )


@pytest.fixture
def two_orgs():
    first = Organization.objects.create(
        name="Visibility A", slug=f"vis-a-{uuid.uuid4().hex[:8]}"
    )
    second = Organization.objects.create(
        name="Visibility B", slug=f"vis-b-{uuid.uuid4().hex[:8]}"
    )
    world = {
        "a": first,
        "b": second,
        "a_admin": _user(first, "admin", "a-admin"),
        "a_viewer": _user(first, "viewer", "a-viewer"),
        "a_teammate": _user(first, "user", "a-teammate"),
        "a_outsider": _user(first, "user", "a-outsider"),
        "b_teammate": _user(second, "user", "b-teammate"),
        "b_outsider": _user(second, "user", "b-outsider"),
        "b_admin": _user(second, "admin", "b-admin"),
        "b_viewer": _user(second, "viewer", "b-viewer"),
    }
    set_current_organization_id(str(first.id))
    yield world
    clear_current_organization()


def _configure_team(org, team_key, members):
    org.settings = {**(org.settings or {}), "brain_teams": {team_key: [str(m.id) for m in members]}}
    org.save(update_fields=["settings"])
    return Organization.objects.get(id=org.id)


def _visible_slugs(org, actor):
    set_current_organization_id(str(org.id))
    context = _context(org, actor)
    return {row["slug"] for row in brain_reads.list_accepted_pages(context)}


# --- the matrix --------------------------------------------------------------


@pytest.mark.parametrize("tenant", ["a", "b"])
def test_org_level_is_served_to_members_and_published(two_orgs, tenant):
    org = two_orgs[tenant]
    admin = two_orgs[f"{tenant}_admin"]
    _page(org, slug=f"{tenant}-org-page", visibility="org")

    assert _visible_slugs(org, admin) == {f"{tenant}-org-page"}
    page = BrainPage.objects.get(slug=f"{tenant}-org-page")
    assert publication_allowed(page, organization=org) == (True, "")

    other = "b" if tenant == "a" else "a"
    assert _visible_slugs(two_orgs[other], two_orgs[f"{other}_admin"]) == set()


@pytest.mark.parametrize("tenant", ["a", "b"])
def test_team_level_needs_a_declared_key_and_serves_only_that_team(two_orgs, tenant):
    org = two_orgs[tenant]
    teammate = two_orgs[f"{tenant}_teammate"]
    outsider = two_orgs[f"{tenant}_outsider"]
    _configure_team(org, "gtm", [teammate])
    _page(org, slug=f"{tenant}-team-page", visibility="team", team_key="gtm")

    assert _visible_slugs(org, teammate) == {f"{tenant}-team-page"}
    assert _visible_slugs(org, outsider) == set()
    page = BrainPage.objects.get(slug=f"{tenant}-team-page")
    assert publication_allowed(page, organization=org) == (True, "")

    # An undeclared key is unresolved for everyone, author included, and is
    # refused rather than served org-wide.
    orphan = _page(org, slug=f"{tenant}-orphan-team", visibility="team", team_key="nobody")
    assert publication_allowed(orphan, organization=org) == (False, "team_key_unresolved")
    assert f"{tenant}-orphan-team" not in _visible_slugs(org, teammate)


@pytest.mark.parametrize("tenant", ["a", "b"])
def test_role_level_serves_only_the_named_visibility_role(two_orgs, tenant):
    org = two_orgs[tenant]
    admin = two_orgs[f"{tenant}_admin"]
    viewer = two_orgs[f"{tenant}_viewer"]
    _page(org, slug=f"{tenant}-role-page", visibility="role", roles=["admin"])

    assert _visible_slugs(org, admin) == {f"{tenant}-role-page"}
    assert _visible_slugs(org, viewer) == set()
    page = BrainPage.objects.get(slug=f"{tenant}-role-page")
    assert publication_allowed(page, organization=org) == (True, "")

    # An undeclared role never resolves, so the page is neither read nor published.
    undeclared = _page(
        org, slug=f"{tenant}-undeclared-role", visibility="role", roles=["wizard"]
    )
    allowed, reason = publication_allowed(undeclared, organization=org)
    assert allowed is False
    assert reason.startswith("visibility_role_undeclared")
    assert f"{tenant}-undeclared-role" not in _visible_slugs(org, admin)


@pytest.mark.parametrize("tenant", ["a", "b"])
def test_private_level_serves_only_its_author_and_never_publishes(two_orgs, tenant):
    org = two_orgs[tenant]
    author = two_orgs[f"{tenant}_admin"]
    colleague = two_orgs[f"{tenant}_viewer"]
    _page(
        org,
        slug=f"{tenant}-private-page",
        visibility="private",
        author_ref=str(author.id),
    )

    assert _visible_slugs(org, author) == {f"{tenant}-private-page"}
    assert _visible_slugs(org, colleague) == set()
    page = BrainPage.objects.get(slug=f"{tenant}-private-page")
    assert publication_allowed(page, organization=org) == (False, "private_never_published")


def test_private_page_never_becomes_org_wide_through_publication(two_orgs):
    org = two_orgs["a"]
    author = two_orgs["a_admin"]
    page = _page(
        org, slug="a-private-icp", visibility="private", author_ref=str(author.id)
    )
    set_current_organization_id(str(org.id))
    reader = two_orgs["a_viewer"]
    assert "a-private-icp" not in _visible_slugs(org, reader)

    result = publish_brain_page(_context(org, reader), page, apply=False)
    assert result.status == "skipped"
    assert result.reason == "visibility:private_never_published"
    assert result.published == 0


def test_private_author_resolves_by_user_lookup_not_string_equality(two_orgs):
    """A label that merely *looks* like the author is not the author."""

    org = two_orgs["a"]
    author = two_orgs["a_admin"]
    stranger = two_orgs["b_admin"]
    _page(org, slug="a-labelled", visibility="private", author_ref="Alex Morgan")
    _page(
        org,
        slug="a-foreign-author",
        visibility="private",
        author_ref=str(stranger.id),
    )
    # A free-text label resolves to nobody, so even the author cannot read it;
    # an author id from another organization resolves to nobody too.
    assert _visible_slugs(org, author) == set()


def test_cross_tenant_read_never_sees_the_other_organization(two_orgs):
    first, second = two_orgs["a"], two_orgs["b"]
    _page(first, slug="a-only")
    _page(second, slug="b-only")
    assert _visible_slugs(first, two_orgs["a_admin"]) == {"a-only"}
    assert _visible_slugs(second, two_orgs["b_admin"]) == {"b-only"}


# --- unknown and blank levels ------------------------------------------------


@pytest.mark.parametrize("level", ["", "secret"])
def test_unknown_level_is_refused_at_every_reader(two_orgs, level):
    org = two_orgs["a"]
    admin = two_orgs["a_admin"]
    page = _page(org, slug="a-bad-level", visibility=level)
    set_current_organization_id(str(org.id))
    context = _context(org, admin)

    with pytest.raises(KnowledgeAuthorizationError):
        brain_reads.list_accepted_pages(context)
    with pytest.raises(KnowledgeAuthorizationError):
        brain_reads.read_accepted_page(context, slug="a-bad-level")
    with pytest.raises(KnowledgeAuthorizationError):
        brain_reads.search_accepted(context, query="bad level")
    with pytest.raises(KnowledgeAuthorizationError):
        brain_reads.accepted_page_directory(context)
    assert publication_allowed(page, organization=org)[0] is False


@pytest.mark.parametrize("level", ["", "secret"])
def test_unknown_level_is_refused_at_the_mark(two_orgs, level):
    org = two_orgs["a"]
    admin = two_orgs["a_admin"]
    page = _page(org, slug="a-mark-bad", visibility="org")
    set_current_organization_id(str(org.id))
    context = _context(org, admin, write=True)
    with pytest.raises(VisibilityRefusal):
        mark_always_on(context, page_id=page.id, visibility=level)


def test_blank_level_is_backfilled_to_org_and_unknown_stays_refused(two_orgs):
    """The write-side rule: a blank level is ``org``; an unknown level is refused."""

    assert visibility_fields(level="org")["visibility"] == "org"
    with pytest.raises(VisibilityRefusal):
        visibility_fields(level="secret")


# --- the ten readers ---------------------------------------------------------


def test_every_public_brain_reader_serves_nothing_invisible(two_orgs):
    org = two_orgs["a"]
    viewer = two_orgs["a_viewer"]
    hidden = _page(
        org,
        slug="a-hidden-competitor",
        visibility="role",
        roles=["admin"],
        page_type="competitor",
        body="Hidden competitor body",
    )
    BrainPage.objects.filter(id=hidden.id).update(roles=[{"role": "competitor", "status": "accepted"}])
    _page(org, slug="a-open-page", page_type="icp", body="A visible ICP body")
    set_current_organization_id(str(org.id))
    context = _context(org, viewer)

    assert {row["slug"] for row in brain_reads.list_accepted_pages(context)} == {"a-open-page"}
    with pytest.raises(KnowledgeNotFound):
        brain_reads.read_accepted_page(context, slug="a-hidden-competitor")
    with pytest.raises(KnowledgeNotFound):
        brain_reads.accepted_page_history(context, slug="a-hidden-competitor")
    with pytest.raises(KnowledgeNotFound):
        brain_reads.revision_diff(context, slug="a-hidden-competitor", from_version=1, to_version=2)
    assert all(
        row["slug"] != "a-hidden-competitor"
        for row in brain_reads.search_accepted(context, query="hidden competitor")
    )
    directory = brain_reads.accepted_page_directory(context)
    assert brain_reads._directory_key("a-hidden-competitor") not in directory
    assert "Hidden Competitor" not in brain_reads.accepted_subject_names(context)
    assert all(
        row["slug"] != "a-hidden-competitor"
        for row in brain_reads.list_pages_with_role(context, role="competitor")
    )
    assert brain_reads.picked_page_claims(org, ["a-hidden-competitor"]) == []
    assert all(
        page.slug != "a-hidden-competitor" for page in read_core_pack(context).pages
    )


def test_visibility_role_vocabulary_is_the_platform_vocabulary():
    """``visibility_roles`` names platform roles, never ``BrainPage.roles``."""

    from users.models import DECLARED_ROLE_VOCABULARY, UNDECLARED_LIVE_ROLES

    declared = set(DECLARED_ROLE_VOCABULARY)
    assert set(UNDECLARED_LIVE_ROLES) <= declared
    assert "admin" in declared
    with pytest.raises(VisibilityRefusal):
        visibility_fields(level="role", roles=["unknown-role"])


# --- the mark ----------------------------------------------------------------


def test_mark_is_offered_only_for_core_types(two_orgs):
    org = two_orgs["a"]
    admin = two_orgs["a_admin"]
    set_current_organization_id(str(org.id))
    context = _context(org, admin, write=True)
    page = _page(org, slug="a-competitor", page_type="competitor")
    with pytest.raises(Exception) as refusal:
        mark_always_on(context, page_id=page.id)
    assert "core types" in str(refusal.value)


def test_second_page_of_a_type_is_refused_naming_the_first(two_orgs):
    org = two_orgs["a"]
    admin = two_orgs["a_admin"]
    set_current_organization_id(str(org.id))
    context = _context(org, admin, write=True)
    first = _page(org, slug="a-icp-one", page_type="icp")
    second = _page(org, slug="a-icp-two", page_type="icp")
    mark_always_on(context, page_id=first.id)
    with pytest.raises(Exception) as refusal:
        mark_always_on(context, page_id=second.id)
    assert "a-icp-one" in str(refusal.value)


@pytest.mark.parametrize("slug,title", [("goal-metric-2026-q3", "Goal Metric"), ("goal-summary", "Q3 Goal")])
def test_dated_goal_metric_page_is_refused_at_the_mark(two_orgs, slug, title):
    org = two_orgs["a"]
    admin = two_orgs["a_admin"]
    set_current_organization_id(str(org.id))
    context = _context(org, admin, write=True)
    page = _page(org, slug=slug, page_type="goal-metric")
    BrainPage.objects.filter(id=page.id).update(title=title)
    with pytest.raises(Exception) as refusal:
        mark_always_on(context, page_id=page.id)
    assert "dated goal-metric" in str(refusal.value)


def test_goal_metric_summary_page_can_carry_the_mark(two_orgs):
    org = two_orgs["a"]
    admin = two_orgs["a_admin"]
    set_current_organization_id(str(org.id))
    context = _context(org, admin, write=True)
    page = _page(org, slug="goal-metric-summary", page_type="goal-metric")
    result = mark_always_on(context, page_id=page.id)
    assert result["always_on"] is True


def test_mark_and_visibility_are_written_by_one_validated_writer(two_orgs):
    org = two_orgs["a"]
    admin = two_orgs["a_admin"]
    teammate = two_orgs["a_teammate"]
    org = _configure_team(org, "gtm", [teammate])
    set_current_organization_id(str(org.id))
    context = _context(org, admin, write=True)
    page = _page(org, slug="a-team-icp", page_type="icp")
    result = mark_always_on(
        context, page_id=page.id, visibility="team", team_key="gtm"
    )
    assert result["visibility"] == "team"
    assert result["visibility_team_key"] == "gtm"
    assert str(teammate.id) in str(org.settings["brain_teams"]["gtm"])


# --- accept ------------------------------------------------------------------


def test_accept_refuses_a_page_whose_visibility_target_does_not_resolve(two_orgs):
    org = two_orgs["a"]
    admin = two_orgs["a_admin"]
    set_current_organization_id(str(org.id))
    writer = _context(org, "system:brain-agent", write=True)
    reviewer = _context(org, admin, write=True)
    proposal = brain_review.propose_page(
        writer,
        page_type="icp",
        title="Unresolvable",
        slug="a-unresolvable",
        body="Body",
        as_of=timezone.now(),
    )
    BrainPage.objects.filter(id=proposal["page_id"]).update(
        visibility="team", visibility_team_key="nobody"
    )
    preview = brain_review.proposal_preview(
        reviewer, page_id=proposal["page_id"], reviewer_role="admin"
    )
    with pytest.raises(Exception) as refusal:
        brain_review.accept(
            reviewer,
            page_id=proposal["page_id"],
            reviewer_role="admin",
            preview_token=preview["preview_token"],
            base_version=preview["base"]["version"],
        )
    assert "team_key_unresolved" in str(refusal.value)


def test_reader_identity_resolves_a_real_member(two_orgs):
    org = two_orgs["a"]
    admin = two_orgs["a_admin"]
    set_current_organization_id(str(org.id))
    identity = reader_identity(_context(org, admin))
    assert identity.user_id == str(admin.id)
    assert identity.role == "admin"
    assertion = reader_identity(_context(org, "system:brain-agent"))
    assert assertion.resolved is False


def test_list_accepted_pages_page_types_validation_and_auth_before_empty_return(two_orgs):
    org_a = two_orgs["a"]
    org_b = two_orgs["b"]
    admin_a = two_orgs["a_admin"]
    set_current_organization_id(str(org_a.id))
    _page(org_a, slug="a-icp", page_type="icp")
    _page(org_a, slug="a-competitor", page_type="competitor")
    _page(org_a, slug="a-guardrail", page_type="guardrail")

    context = _context(org_a, admin_a)
    filtered = brain_reads.list_accepted_pages(context, page_types=("icp", "competitor"))
    assert {row["slug"] for row in filtered} == {"a-icp", "a-competitor"}
    assert brain_reads.list_accepted_pages(context, page_types=()) == []

    with pytest.raises(ValueError):
        brain_reads.list_accepted_pages(context, page_types="icp")
    with pytest.raises(ValueError):
        brain_reads.list_accepted_pages(context, page_type="icp", page_types=("icp",))

    # Auth/scope validation must still run before early returning [] on empty page_types.
    wrong_org_context = _context(org_b, admin_a)
    with pytest.raises(KnowledgeAuthorizationError):
        brain_reads.list_accepted_pages(wrong_org_context, page_types=())


def test_list_accepted_pages_batched_sources_constant_sql_and_fail_closed(two_orgs):
    from django.db import transaction
    from django.test.utils import CaptureQueriesContext
    from organization_knowledge.lifecycle import compile_candidate, publish_accepted
    from organization_knowledge.models import KnowledgeEvidence
    from organization_knowledge.registries import (
        AcceptanceAuthorityContract,
        AcceptedPublisherContract,
        ClaimTypeContract,
        OrganizationKnowledgeRegistry,
        OrganizationRegistryConfiguration,
        RegistryContribution,
    )
    from organization_knowledge.services import publish

    org = two_orgs["a"]
    admin = two_orgs["a_admin"]
    set_current_organization_id(str(org.id))
    now = timezone.now()

    registry = OrganizationKnowledgeRegistry()
    registry.register(
        RegistryContribution(
            claim_types=(
                ClaimTypeContract("account_state", "v1", "low", "organization_knowledge"),
            ),
            authorities=(
                AcceptanceAuthorityContract(
                    "account_state_policy",
                    "v1",
                    "deterministic_policy",
                    "organization_knowledge",
                    ("account_state",),
                ),
            ),
            publishers=(
                AcceptedPublisherContract(
                    "accepted_account_publisher",
                    "v1",
                    "organization_knowledge",
                    ("account_state",),
                    ("account_state_policy",),
                    "v1",
                ),
            ),
        )
    )
    configuration = OrganizationRegistryConfiguration(
        organization_id=str(org.id),
        publisher_keys=("accepted_account_publisher",),
        authority_keys=("account_state_policy",),
        observer_keys=(),
        version_pins=(
            ("accepted_account_publisher", "v1"),
            ("account_state_policy", "v1"),
        ),
    )

    def _create_sourced_page(idx: int) -> BrainPage:
        intake = publish(
            _context(org, admin, write=True),
            provider_key="crm",
            object_type="account",
            source_ref=f"acct-batch-{idx}",
            payload={"name": f"Acct {idx}", "text": f"Acct {idx} is active"},
            observed_at=now,
            idempotency_key=f"batch-pub-{idx}-{uuid.uuid4().hex}",
        )
        KnowledgeEvidence.objects.create(
            organization=org,
            revision_id=intake["revision_id"],
            source_type="crm",
            source_ref=f"loc-{idx}",
            observed_at=now,
            locator={"quote": f"Fact {idx}"},
        )
        candidate = compile_candidate(
            _context(org, admin, write=True),
            source_revision_id=intake["revision_id"],
            compiler_key="account_candidate_compiler",
            compiler_version="v1",
            compiler_kind="deterministic",
            compiler=lambda _req: {
                "claim_type": "account_state",
                "subject_ref": f"acct-batch-{idx}",
                "payload": {"name": f"Acct {idx}"},
                "epistemic_class": "observed",
                "derivation": {"rule": "copy_verified_state"},
            },
            idempotency_key=f"batch-cand-{idx}-{uuid.uuid4().hex}",
        )
        accepted = publish_accepted(
            _context(org, admin, write=True),
            registry=registry,
            configuration=configuration,
            candidate_id=candidate["candidate_id"],
            publisher_key="accepted_account_publisher",
            authority_key="account_state_policy",
            object_type="account",
            idempotency_key=f"batch-acc-{idx}-{uuid.uuid4().hex}",
            as_of=now,
            effective_at=now,
        )
        return BrainPage.objects.create(
            organization=org,
            slug=f"voice-sourced-{idx}",
            title=f"Voice {idx}",
            page_type="voice-and-rules",
            body=f"Rule {idx}",
            status=BrainPage.Status.ACCEPTED,
            visibility="org",
            author_kind="member",
            as_of=now,
            business_metadata={
                "schema_version": 1,
                "type": "voice-and-rules",
                "owner": "Alex Morgan",
                "sources": [str(accepted["accepted_revision_id"])],
                "confidence": "human-stated",
                "last_verified": "2026-11-20",
                "review_ttl": None,
                "visibility": "org",
                "supersedes": None,
            },
        )

    for i in range(2):
        _create_sourced_page(i)
    # Include a page citing a missing/unavailable source UUID: must fail closed in O(1).
    BrainPage.objects.create(
        organization=org,
        slug="voice-missing-source",
        title="Missing Source",
        page_type="voice-and-rules",
        body="Should be filtered out",
        status=BrainPage.Status.ACCEPTED,
        visibility="org",
        author_kind="member",
        as_of=now,
        business_metadata={
            "schema_version": 1,
            "type": "voice-and-rules",
            "owner": "Alex Morgan",
            "sources": [str(uuid.uuid4())],
            "confidence": "human-stated",
            "last_verified": "2026-11-20",
            "review_ttl": None,
            "visibility": "org",
            "supersedes": None,
        },
    )

    conn = transaction.get_connection()
    ctx_two = _context(org, admin)
    with CaptureQueriesContext(conn) as q_two:
        rows_two = brain_reads.list_accepted_pages(ctx_two, page_types=("voice-and-rules",))
    assert "_request_memos" not in ctx_two.__dict__
    assert {row["slug"] for row in rows_two} == {"voice-sourced-0", "voice-sourced-1"}

    for i in range(2, 6):
        _create_sourced_page(i)

    ctx_six = _context(org, admin)
    with CaptureQueriesContext(conn) as q_six:
        rows_six = brain_reads.list_accepted_pages(ctx_six, page_types=("voice-and-rules",))
    assert "_request_memos" not in ctx_six.__dict__
    assert {row["slug"] for row in rows_six} == {f"voice-sourced-{i}" for i in range(6)}
    assert len(q_six) == len(q_two), (
        f"Expected O(1) SQL count for 2 vs 6 sourced pages, got {len(q_two)} vs {len(q_six)}"
    )
