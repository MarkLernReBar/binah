"""Nightly dreaming derives from the ``org`` audience and nothing else.

Tending runs as a system principal, which resolves no team, no visibility role and
no private author. A page at any other level is therefore not knowledge the night
may reason over: its title, body or claims can never become a link note, a quoted
conflict or an insight on a page the workspace reads. This module pins both halves
of that statement:

* the public-context relationship is still generated (an unreachable org page is
  linked to the org page it is most about, and auto-apply writes that note);
* restricted evidence is absent from the plan, the written proposal, the applied
  public body and the nightly report.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone as dt_timezone

import pytest
from django.utils import timezone

from context_profiles.tenant_scope import bound_organization_leg
from organization_knowledge import dreaming
from organization_knowledge.dreaming_tending import (
    NOTES_HEADING,
    load_snapshot,
    plan_conflicts,
    plan_links,
    tend_brain,
)
from organization_knowledge.models import BrainClaim, BrainLink, BrainPage, BrainPageEdit
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Membership, Organization, User, UserProfile

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.override_settings(TENANT_RLS_ENABLED=True),
]

#: Wording that exists only on restricted pages or in drafts. Every assertion below
#: looks for these strings because a leak is exactly their appearance elsewhere.
TEAM_TITLE = "Executive Compensation Review"
TEAM_BODY = (
    "The executive compensation review keeps the confidential salary band for the "
    "leadership team and the retention plan."
)
TEAM_CLAIM = "The retry window is 9 hours for the compensation review cohort."
PRIVATE_TITLE = "Acquisition Terms Memo"
PRIVATE_BODY = (
    "The acquisition terms memo records the confidential purchase price and the "
    "retention plan for the founding team."
)
DRAFT_TITLE = "Draft Retry Policy"
DRAFT_CLAIM = "The retry window is 6 hours while the policy is still a draft."
NIGHT = datetime(2026, 12, 5, 2, 0, tzinfo=dt_timezone.utc)


def _user(organization, label, role="admin"):
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        username=f"{label}-{suffix}",
        email=f"{label}-{suffix}@example.com",
        password="x-pass-12345",
    )
    UserProfile.objects.create(user=user, organization=organization, role=role)
    Membership.objects.create(
        organization=organization, user=user, role=role, is_active=True
    )
    return user


@pytest.fixture
def world():
    organization = Organization.objects.create(
        name="Dreaming Audience", slug=f"dreaming-audience-{uuid.uuid4().hex[:8]}"
    )
    set_current_organization_id(str(organization.id))
    author = _user(organization, "dream-author")
    organization.settings = {
        "brain_teams": {"leadership": [str(author.id)]},
        "knowledge_tending_auto_apply_enabled": True,
    }
    organization.save(update_fields=["settings"])
    yield {"org": organization, "author": author}
    clear_current_organization()


def _page(
    organization,
    *,
    slug,
    title,
    body,
    visibility="org",
    page_type="concept",
    status=BrainPage.Status.ACCEPTED,
    author_ref="",
    team_key="",
    roles=None,
    source_projection_id=None,
):
    with bound_organization_leg(organization):
        return BrainPage.all_objects.create(
            organization=organization,
            page_type=page_type,
            title=title,
            slug=slug,
            body=body,
            status=status,
            as_of=timezone.now(),
            author_kind=BrainPage.AuthorKind.MEMBER,
            author_ref=author_ref,
            visibility=visibility,
            visibility_team_key=team_key,
            visibility_roles=roles,
            source_projection_id=source_projection_id,
        )


def _claim(
    organization,
    page,
    text,
    *,
    source_ref="doc:test",
    status=BrainClaim.Status.ACCEPTED,
):
    with bound_organization_leg(organization):
        return BrainClaim.all_objects.create(
            organization=organization,
            page=page,
            text=text,
            source_ref=source_ref,
            observed_at=timezone.now(),
            status=status,
        )


def _context(organization, night=NIGHT):
    return dreaming.dreaming_context(organization_id=organization.id, night=night.date())


def _seed(world):
    """Two related org pages plus the restricted rows a night must not read."""

    organization = world["org"]
    author = world["author"]
    runbook = _page(
        organization,
        slug="deployment-runbook",
        title="Deployment Runbook",
        body=(
            "Deploy the service with the blue green workflow and the rollback plan "
            "that every release keeps."
        ),
    )
    release = _page(
        organization,
        slug="release-process",
        title="Release Process",
        body=(
            "The release process uses the blue green workflow and the rollback plan "
            "for every release."
        ),
    )
    # A different unit from the release claims below, so the runbook is not itself
    # drawn into a conflict and its link note can be auto-applied.
    _claim(
        organization,
        runbook,
        "The deployment rollback takes 20 minutes.",
    )
    _claim(organization, release, "The retry window is 4 hours for a release rollback.")
    # A pending claim attached to a readable org page is still a second opinion the
    # night may raise; only the restricted/draft claims below must disappear.
    _claim(
        organization,
        release,
        "The retry window is 7 hours for a release rollback.",
        status=BrainClaim.Status.PROPOSED,
    )

    team_page = _page(
        organization,
        slug="executive-compensation-review",
        title=TEAM_TITLE,
        body=TEAM_BODY,
        visibility="team",
        team_key="leadership",
    )
    _claim(organization, team_page, TEAM_CLAIM)

    private_page = _page(
        organization,
        slug="acquisition-terms-memo",
        title=PRIVATE_TITLE,
        body=PRIVATE_BODY,
        visibility="private",
        author_ref=str(author.id),
    )

    draft = _page(
        organization,
        slug="draft-retry-policy",
        title=DRAFT_TITLE,
        body="The retry window is under review while the policy is still a draft.",
        status=BrainPage.Status.PROPOSED,
    )
    _claim(
        organization,
        draft,
        DRAFT_CLAIM,
        source_ref="connected-source:slack:C0DRAFT",
        status=BrainClaim.Status.PROPOSED,
    )
    return {
        "runbook": runbook,
        "release": release,
        "team": team_page,
        "private": private_page,
        "draft": draft,
    }


def _restricted_strings() -> tuple[str, ...]:
    return (TEAM_TITLE, TEAM_CLAIM, PRIVATE_TITLE, PRIVATE_BODY, DRAFT_TITLE, DRAFT_CLAIM)


def test_snapshot_reads_only_org_pages_and_their_claims(world):
    pages = _seed(world)
    organization = world["org"]

    with bound_organization_leg(organization):
        snapshot = load_snapshot(organization.id, as_of=NIGHT)

    slugs = {page.slug for page in snapshot.pages}
    assert slugs == {"deployment-runbook", "release-process"}
    loaded_ids = {page.id for page in snapshot.pages}
    for key in ("team", "private", "draft"):
        assert str(pages[key].id) not in loaded_ids
    proposed_texts = {claim.text for claim in snapshot.proposed_claims}
    assert "The retry window is 7 hours for a release rollback." in proposed_texts
    assert DRAFT_CLAIM not in proposed_texts
    assert TEAM_CLAIM not in proposed_texts


def test_public_relationship_is_generated_and_restricted_evidence_is_not(world):
    pages = _seed(world)
    organization = world["org"]

    with bound_organization_leg(organization):
        snapshot = load_snapshot(organization.id, as_of=NIGHT)
        links = plan_links(snapshot)
        conflicts = plan_conflicts(snapshot)
        result = tend_brain(_context(organization), night=NIGHT.date(), as_of=NIGHT)

    # The public-context relationship exists: the unreachable runbook is connected
    # to the release page it shares its workflow and rollback terms with.
    runbook_links = [change for change in links if change.page_slug == "deployment-runbook"]
    assert runbook_links, "an unreachable org page must still be linked to its org neighbour"
    assert runbook_links[0].related_slugs == ("release-process",)
    assert "[[Release Process]]" in runbook_links[0].note

    # No plan may quote a restricted title or claim, in either direction.
    planned_text = " | ".join(
        f"{change.note} {change.why}" for change in [*links, *conflicts]
    )
    for forbidden in _restricted_strings():
        assert forbidden not in planned_text
    # The conflict the restricted claim would have raised is absent; the pending
    # claim attached to the readable page is still allowed to raise one.
    assert {change.page_slug for change in conflicts} == {"release-process"}
    assert not any("9 hours" in change.note for change in conflicts)
    assert any("7 hours" in change.note for change in conflicts)

    with bound_organization_leg(organization):
        report = dreaming._report_changes(_context(organization), result.as_dict())
        edits = list(
            BrainPageEdit.all_objects.filter(organization=organization).values_list(
                "page_id", "body", "reason"
            )
        )
        after = load_snapshot(organization.id, as_of=NIGHT)

    report_text = " | ".join(
        f"{change['note']} {change['why']} "
        + " ".join(f"{page['title']} {page['slug']}" for page in change["pages"])
        for change in report
    )
    for forbidden in _restricted_strings():
        assert forbidden not in report_text

    # No dreaming edit was written against a restricted page, and no edit body or
    # reason carries restricted evidence.
    restricted_ids = {
        str(pages["team"].id),
        str(pages["private"].id),
        str(pages["draft"].id),
    }
    assert edits
    assert all(str(page_id) not in restricted_ids for page_id, _body, _reason in edits)
    edit_text = " | ".join(f"{body} {reason}" for _page_id, body, reason in edits)
    for forbidden in _restricted_strings():
        assert forbidden not in edit_text

    # Auto-apply is on in this workspace, so the runbook's link note is already in
    # the public body: the applied text names the public page and nothing restricted.
    applied = next(page for page in after.pages if page.slug == "deployment-runbook")
    assert NOTES_HEADING in applied.body
    assert "[[Release Process]]" in applied.body
    for forbidden in _restricted_strings():
        assert forbidden not in applied.body

    # The restricted pages themselves were never edited by the night.
    with bound_organization_leg(organization):
        for key in ("team", "private", "draft"):
            page = BrainPage.all_objects.get(id=pages[key].id)
            assert NOTES_HEADING not in page.body


def test_restricted_page_never_becomes_a_link_target(world):
    """A restricted page cannot be linked even when it shares the orphan's words."""

    organization = world["org"]
    _page(
        organization,
        slug="rollback-checklist",
        title="Rollback Checklist",
        body="Confidential salary band leadership retention plan workflow rollback.",
    )
    team_page = _page(
        organization,
        slug="compensation-plan",
        title=TEAM_TITLE,
        body="Confidential salary band leadership retention plan workflow rollback.",
        visibility="team",
        team_key="leadership",
    )

    with bound_organization_leg(organization):
        snapshot = load_snapshot(organization.id, as_of=NIGHT)
        links = plan_links(snapshot)

    assert "rollback-checklist" in {page.slug for page in snapshot.pages}
    assert team_page.slug not in {page.slug for page in snapshot.pages}
    assert links == []


def test_restricted_link_cannot_mask_a_public_orphan(world):
    """A link from a restricted page does not make a public page look reachable."""

    organization = world["org"]
    author = world["author"]
    orphan = _page(
        organization,
        slug="incident-postmortem",
        title="Incident Postmortem",
        body="The incident postmortem records the rollback plan and the blue green cutover.",
    )
    other = _page(
        organization,
        slug="cutover-plan",
        title="Cutover Plan",
        body="The cutover plan uses the blue green workflow and the rollback plan.",
    )
    private_page = _page(
        organization,
        slug="board-notes",
        title="Board Notes",
        body="Board notes link to [[Incident Postmortem]].",
        visibility="private",
        author_ref=str(author.id),
    )
    with bound_organization_leg(organization):
        BrainLink.all_objects.create(
            organization=organization,
            source_page=private_page,
            target_page=orphan,
            anchor_text=orphan.title,
        )

    with bound_organization_leg(organization):
        snapshot = load_snapshot(organization.id, as_of=NIGHT)
        links = plan_links(snapshot)

    orphan_links = [change for change in links if change.page_slug == orphan.slug]
    assert orphan_links, "a link from a restricted page must not hide a public orphan"
    assert orphan_links[0].related_slugs == (other.slug,)
