"""Nightly dreaming derives only from the org audience, source grants included.

The signal readers name page titles, claim text and outside source references in a
proposal the whole workspace reads. They therefore read exactly what a member with
zero access grants may read: a level an unresolved system reader resolves, and -- for
a source-backed page -- a projection that is still current, eligible and needs no
grant. This module pins both halves of the rule:

* two eligible approved public imports about one subject still produce the
  relationship, naming both pieces and both outside source references;
* a ``team``, ``role`` or ``private`` page, a page at an unresolvable level, a
  projection that requires an access grant and a projection that is no longer
  eligible contribute no read, no observation, no proposal and no report line.

Synthetic material only: the approved imports are written through
``tests.import_fixture`` (real projection rows, no provider call), and the night runs
through the production dreaming entry point against a fixture database.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone as dt_timezone

import pytest
from django.utils import timezone

from organization_knowledge import dreaming
from organization_knowledge.brain_audience import org_audience_page_ids
from organization_knowledge.consolidation import FLAG
from organization_knowledge.dreaming import run_dreaming
from organization_knowledge.dreaming_signals import (
    IMPORTED_SOURCE_RELATIONSHIP,
    UNLINKED_PAGES,
    load_signal_reads,
)
from organization_knowledge.models import BrainClaim, BrainPage, BrainPageEdit
from organization_knowledge.tests.import_fixture import accepted_source, source_backed_piece
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Membership, Organization, User, UserProfile

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.override_settings(TENANT_RLS_ENABLED=True),
]

NIGHT = date(2026, 12, 5)
NIGHT_AT = datetime(2026, 12, 5, 2, 0, tzinfo=dt_timezone.utc)

#: Public material: two approved imports from different providers about one subject.
PUBLIC_TITLES = (
    "Northwind pricing objection",
    "Northwind pricing objection from procurement",
)
PUBLIC_REFS = ("slack:C0AUDIENCE:1700000000.000100", "hubspot:deal-4242")

#: Restricted material. Every string below must be absent from every nightly read,
#: observation, proposal and report; a leak is exactly its appearance there.
TEAM_TITLE = "Executive Compensation Review"
TEAM_CLAIM = "The compensation review band is 240000 for the leadership cohort."
ROLE_TITLE = "Board Retention Plan"
ROLE_CLAIM = "The board retention plan vests over four years for named officers."
PRIVATE_TITLE = "Acquisition Terms Memo"
PRIVATE_CLAIM = "The acquisition memo records a 41000000 purchase price."
UNRESOLVED_TITLE = "Unlevelled Draft Note"
UNRESOLVED_CLAIM = "The unlevelled note has no audience that resolves."
GRANT_TITLE = "Northwind pricing objection under NDA"
GRANT_REF = "hubspot:deal-restricted-1"
INELIGIBLE_TITLE = "Northwind pricing objection withdrawn"
INELIGIBLE_REF = "slack:C0WITHDRAWN:1700000000.000300"


def _restricted_strings() -> tuple[str, ...]:
    return (
        TEAM_TITLE,
        TEAM_CLAIM,
        ROLE_TITLE,
        ROLE_CLAIM,
        PRIVATE_TITLE,
        PRIVATE_CLAIM,
        UNRESOLVED_TITLE,
        UNRESOLVED_CLAIM,
        GRANT_TITLE,
        GRANT_REF,
        INELIGIBLE_TITLE,
        INELIGIBLE_REF,
    )


def _user(organization, label, role="admin"):
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        username=f"{label}-{suffix}",
        email=f"{label}-{suffix}@example.com",
        password="x-pass-12345",
    )
    UserProfile.objects.create(user=user, organization=organization, role=role)
    Membership.objects.create(organization=organization, user=user, role=role, is_active=True)
    return user


def _page(
    organization,
    *,
    slug,
    title,
    body="",
    visibility="org",
    team_key="",
    roles=None,
    author_ref="",
):
    return BrainPage.all_objects.create(
        organization=organization,
        page_type="concept",
        title=title,
        slug=slug,
        body=body,
        status=BrainPage.Status.ACCEPTED,
        as_of=timezone.now(),
        author_kind=BrainPage.AuthorKind.MEMBER,
        author_ref=author_ref,
        visibility=visibility,
        visibility_team_key=team_key,
        visibility_roles=roles,
    )


def _claim(organization, page, text, *, source_ref="doc:test"):
    return BrainClaim.all_objects.create(
        organization=organization,
        page=page,
        text=text,
        source_ref=source_ref,
        observed_at=timezone.now(),
        status=BrainClaim.Status.ACCEPTED,
    )


def _edits(organization, page, count=2):
    """Enough proposed edits that the churn reader would name the page if it could."""

    for index in range(count):
        BrainPageEdit.objects.create(
            organization=organization,
            page=page,
            title=page.title,
            body=f"Proposed body {index}.",
            reason="A person proposed an edit.",
            proposed_by="member:1",
            base_version=index + 1,
        )


@pytest.fixture
def world():
    organization = Organization.objects.create(
        name="Dreaming Audience Signals", slug=f"dream-audience-{uuid.uuid4().hex[:8]}"
    )
    set_current_organization_id(str(organization.id))
    author = _user(organization, "audience-author")
    organization.settings = {
        "brain_teams": {"leadership": [str(author.id)]},
        FLAG: True,
    }
    organization.save(update_fields=["settings"])
    yield {"org": organization, "author": author}
    clear_current_organization()


def _public_pieces(organization):
    """Two eligible approved imports from different providers, one shared subject."""

    pieces = []
    for title, raw_ref, claim_text, day in (
        PUBLIC_TITLES[0], PUBLIC_REFS[0], "Northwind objected to per-seat analytics pricing.", 1
    ), (
        PUBLIC_TITLES[1],
        PUBLIC_REFS[1],
        "Northwind procurement said per-seat analytics pricing did not fit.",
        2,
    ):
        provider, _separator, reference = raw_ref.partition(":")
        source = accepted_source(
            organization,
            provider=provider,
            source_ref=reference,
            name=title,
            text=claim_text,
            observed_at=datetime(2026, 12, day, tzinfo=dt_timezone.utc),
        )
        slug = f"objection-{title.lower().replace(' ', '-')}"
        pieces.append(
            source_backed_piece(
                organization,
                slug=slug,
                title=title,
                claim_text=claim_text,
                source=source,
                observed_at=datetime(2026, 12, day, tzinfo=dt_timezone.utc),
            )
        )
    return pieces


def _restricted_rows(organization, author):
    """Every restricted shape an org audience must not see, each unlinked and edited."""

    team = _page(
        organization,
        slug="executive-compensation-review",
        title=TEAM_TITLE,
        visibility="team",
        team_key="leadership",
    )
    _claim(organization, team, TEAM_CLAIM)

    role = _page(
        organization,
        slug="board-retention-plan",
        title=ROLE_TITLE,
        visibility="role",
        roles=["admin"],
    )
    _claim(organization, role, ROLE_CLAIM)

    private = _page(
        organization,
        slug="acquisition-terms-memo",
        title=PRIVATE_TITLE,
        visibility="private",
        author_ref=str(author.id),
    )
    _claim(organization, private, PRIVATE_CLAIM)

    # A level that does not resolve is ineligible for every reader, including the night.
    unresolved = _page(
        organization, slug="unlevelled-draft-note", title=UNRESOLVED_TITLE, visibility=""
    )
    _claim(organization, unresolved, UNRESOLVED_CLAIM)

    for page in (team, role, private, unresolved):
        _edits(organization, page)

    grant_provider, _s, grant_ref = GRANT_REF.partition(":")
    granted = accepted_source(
        organization,
        provider=grant_provider,
        source_ref=grant_ref,
        name=GRANT_TITLE,
        text="Northwind pricing objection held under an internal-only grant.",
        required_grants=("research_internal",),
        observed_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc),
    )
    grant_piece = source_backed_piece(
        organization,
        slug="objection-northwind-pricing-nda",
        title=GRANT_TITLE,
        claim_text="Northwind pricing objection held under an internal-only grant.",
        source=granted,
        observed_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc),
    )

    withdrawn_provider, _s2, withdrawn_ref = INELIGIBLE_REF.partition(":")
    withdrawn = accepted_source(
        organization,
        provider=withdrawn_provider,
        source_ref=withdrawn_ref,
        name=INELIGIBLE_TITLE,
        text="Northwind pricing objection the source withdrew.",
        projection_status="retracted",
        observed_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc),
    )
    withdrawn_piece = source_backed_piece(
        organization,
        slug="objection-northwind-pricing-withdrawn",
        title=INELIGIBLE_TITLE,
        claim_text="Northwind pricing objection the source withdrew.",
        source=withdrawn,
        observed_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc),
    )
    return {
        "team": team,
        "role": role,
        "private": private,
        "unresolved": unresolved,
        "grant_piece": grant_piece,
        "withdrawn_piece": withdrawn_piece,
    }


def test_a_zero_grant_org_audience_reads_public_imports_and_no_restricted_page(world):
    organization = world["org"]
    public = _public_pieces(organization)
    restricted = _restricted_rows(organization, world["author"])
    restricted_slugs = {
        restricted["team"].slug,
        restricted["role"].slug,
        restricted["private"].slug,
        restricted["unresolved"].slug,
        restricted["grant_piece"].slug,
        restricted["withdrawn_piece"].slug,
    }

    with timezone.override(dt_timezone.utc):
        reads = load_signal_reads(organization.id, NIGHT)

    # The public positive path: two eligible approved imports from different providers
    # still produce one read per piece, each naming its partner.
    imported = [read for read in reads if read.observation_type == IMPORTED_SOURCE_RELATIONSHIP]
    assert [read.read_id for read in imported] == [
        f"brain_imported_piece:{public[0].slug}",
        f"brain_imported_piece:{public[1].slug}",
    ]
    assert PUBLIC_REFS[0] in imported[0].summary
    assert PUBLIC_TITLES[1] in imported[0].summary
    assert PUBLIC_REFS[1] in imported[1].summary
    assert PUBLIC_TITLES[0] in imported[1].summary

    # Nothing restricted reached any reader: no read names a restricted page, and no
    # summary quotes a restricted title, claim or source reference.
    for read in reads:
        page_ref = read.read_id.partition(":")[2]
        assert not any(slug in page_ref for slug in restricted_slugs), read.read_id
        for forbidden in _restricted_strings():
            assert forbidden not in read.summary, (read.read_id, forbidden)
    assert not [read for read in reads if read.observation_type == UNLINKED_PAGES]


def test_the_night_writes_a_public_relationship_and_never_quotes_restricted_evidence(world):
    organization = world["org"]
    public = _public_pieces(organization)
    restricted = _restricted_rows(organization, world["author"])

    set_current_organization_id(str(organization.id))
    try:
        result = run_dreaming(
            dreaming.dreaming_context(organization_id=organization.id, night=NIGHT),
            as_of=NIGHT_AT,
        )
    finally:
        clear_current_organization()

    assert result["status"] == "completed", result
    observations = [
        observation
        for observation in result["observations"]
        if observation["observation_type"] == IMPORTED_SOURCE_RELATIONSHIP
    ]
    assert len(observations) == 1, result["observations"]
    observation = observations[0]
    assert set(observation["source_read_ids"]) == {
        f"brain_imported_piece:{public[0].slug}",
        f"brain_imported_piece:{public[1].slug}",
    }

    proposal = BrainPage.all_objects.get(organization=organization, slug=observation["slug"])
    assert proposal.status == BrainPage.Status.PROPOSED
    claims = list(
        BrainClaim.all_objects.filter(organization=organization, page=proposal).order_by("id")
    )
    assert claims
    assert {claim.status for claim in claims} == {BrainClaim.Status.PROPOSED}
    written = " ".join(
        [
            proposal.title,
            proposal.body,
            " ".join(claim.text for claim in claims),
            " ".join(claim.source_ref for claim in claims),
            " ".join(observation["source_read_ids"]),
        ]
    )
    for title in PUBLIC_TITLES:
        assert title in written
    for source_ref in PUBLIC_REFS:
        assert source_ref in written
    for forbidden in _restricted_strings():
        assert forbidden not in written, forbidden

    # The night wrote nothing against a restricted page, and the report it records
    # carries no restricted title, claim or source reference either.
    restricted_ids = {page.id for page in restricted.values()}
    assert all(str(page.id) not in restricted_ids for page in [proposal])
    report = dreaming.nightly_report(
        dreaming.dreaming_context(organization_id=organization.id, night=NIGHT), night=NIGHT
    )
    report_text = " ".join(
        [
            " ".join(str(item["observation_type"]) for item in report["observations"]),
            " ".join(str(item["slug"]) for item in report["proposals"]),
            " ".join(str(item["title"]) for item in report["proposals"]),
            " ".join(
                f"{claim.get('text', '')} {claim.get('source_ref', '')}"
                for item in report["proposals"]
                for claim in item.get("claims") or []
            ),
            " ".join(
                f"{change.get('note', '')} {change.get('why', '')}"
                for change in report["changes"]
            ),
        ]
    )
    for forbidden in _restricted_strings():
        assert forbidden not in report_text, forbidden

    # And the audience check itself answers for each shape, in one place.
    pages = [
        BrainPage.all_objects.get(organization=organization, id=page.id)
        for page in [
            *public,
            restricted["team"],
            restricted["role"],
            restricted["private"],
            restricted["unresolved"],
            restricted["grant_piece"],
            restricted["withdrawn_piece"],
        ]
    ]
    # Called the way every nightly reader calls it: inside this organization's scope.
    set_current_organization_id(str(organization.id))
    try:
        with timezone.override(dt_timezone.utc):
            audience = org_audience_page_ids(
                pages,
                organization_id=organization.id,
                using="default",
                as_of=NIGHT,
            )
    finally:
        clear_current_organization()
    assert audience == {page.id for page in public}
