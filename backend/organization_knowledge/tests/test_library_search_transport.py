"""The whole-library search route: it exists, it is authenticated, and it answers the wire shape.

The route had no registration at all, so the frontend's ``fetchWikiLibrarySearch`` could only
ever see 404. These cases drive the real URLconf and the real service, and the response is
validated against a hand copy of the strict TypeScript schema
(``frontend/src/features/knowledge/wiki/wikiLibrarySearchContracts.ts``): every object is
``z.strictObject`` there, so a missing key and an extra key are both failures here.
"""

from __future__ import annotations

import uuid
from typing import Literal

from rest_framework.test import APIClient

import pytest
from pydantic import BaseModel, ConfigDict, Field

from organization_knowledge.models import BrainPage
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Membership, Organization, User, UserProfile

BASE = "/api/v1/organization-knowledge/wiki/catalog/search/"

# The route reads through strict Organization Knowledge storage, as every deployed cell
# does; without the setting the request context refuses before the search runs.
pytestmark = pytest.mark.override_settings(TENANT_RLS_ENABLED=True)


# --- a hand copy of the frontend's zod shape (do not edit the frontend) -----------------


class LibraryHitWire(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_key: str = Field(min_length=1)
    title: str = Field(min_length=1)
    kind: Literal["native", "entity", "article", "playbook", "motion_brief"]
    type_label: str = Field(min_length=1)
    quality: Literal["exact", "close", "related"]
    matched: list[str] = Field(min_length=1)
    snippet: str | None
    highlights: list[tuple[int, int]]
    owner: str | None
    recorded_at: str | None


class ReadingWire(BaseModel):
    model_config = ConfigDict(extra="forbid")

    terms: list[str] = Field(min_length=1)
    corrected: list[tuple[str, str]]
    related: list[str]


class SearchedWire(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Null is a coverage miss, never a zero; ``coverage`` names which it is.
    native_pages: int | None = Field(default=None, ge=0)
    entity_pages: int | None = Field(default=None, ge=0)
    entity_pages_unread: int = Field(ge=0)
    complete: bool
    other_pages: int | None = Field(default=None, ge=0)
    coverage: Literal["known", "unknown"]
    revision: str | None = None


class LibrarySearchWire(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    reading: ReadingWire
    results: list[LibraryHitWire]
    total_matches: int = Field(ge=0)
    searched: SearchedWire
    elapsed_ms: int = Field(ge=0)


# --- fixture ---------------------------------------------------------------------------


def _member(organization: Organization, *, label: str, role: str = "admin", member: bool = True):
    token = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        username=f"{label}-{token}",
        email=f"{label}-{token}@example.com",
        password="x-pass-12345",
    )
    UserProfile.objects.create(user=user, organization=organization, role=role)
    if member:
        Membership.objects.create(
            organization=organization,
            user=user,

            role=role,
            is_active=True,
        )
    return user


def _page(organization: Organization, slug: str, title: str, body: str = "") -> BrainPage:
    return BrainPage.all_objects.create(
        organization=organization,
        slug=slug,
        title=title,
        body=body,
        page_type="play",
        status=BrainPage.Status.ACCEPTED,
        author_kind=BrainPage.AuthorKind.MEMBER,
        author_ref="user:test",
        as_of="2026-11-01T00:00:00Z",
        folder="playbooks",
    )


@pytest.fixture
def tenant():
    organization = Organization.objects.create(
        name="Library Search", slug=f"library-search-{uuid.uuid4().hex[:8]}"
    )
    member = _member(organization, label="library-member")
    set_current_organization_id(str(organization.id))
    try:
        yield organization, member
    finally:
        clear_current_organization()


def _client(user: User) -> APIClient:
    client = APIClient()
    client.force_login(user)
    session = client.session
    session["org_id"] = str(user.profile.organization_id)
    session.save()
    return client


@pytest.mark.django_db
@pytest.mark.acceptance
def test_the_route_exists_with_its_published_name_and_answers_the_strict_wire_shape(tenant):
    from django.urls import reverse

    organization, member = tenant
    _page(
        organization,
        "suppress-customers",
        "Suppress customers, never reassign",
        "When a request names a current customer, suppress the contact from outreach.",
    )
    response = _client(member).get(
        reverse("organization_knowledge:wiki-catalog-search"), {"q": "supression"}
    )

    assert response.status_code == 200, response.content
    payload = LibrarySearchWire.model_validate(response.json())
    assert payload.query == "supression"
    assert payload.reading.corrected == [("supression", "suppress")]
    assert [hit.title for hit in payload.results] == ["Suppress customers, never reassign"]
    assert payload.results[0].kind == "native"
    assert payload.searched.native_pages == 1
    assert payload.searched.complete is True
    assert payload.total_matches == 1
    # The strict schema has no field the response may omit or add.
    assert set(response.json()) == {
        "query",
        "reading",
        "results",
        "total_matches",
        "searched",
        "elapsed_ms",
    }


@pytest.mark.django_db
def test_the_route_is_authenticated_and_refuses_a_non_member(tenant):
    organization, _member_user = tenant
    outsider = _member(organization, label="library-outsider", member=False)

    assert APIClient().get(BASE, {"q": "suppress"}).status_code == 403
    refused = _client(outsider).get(BASE, {"q": "suppress"})
    assert refused.status_code == 401
    assert refused.json()["reason"] == "membership_revoked"


@pytest.mark.django_db
def test_the_route_refuses_a_missing_query_and_an_out_of_range_limit(tenant):
    organization, member = tenant
    _page(organization, "suppress-customers", "Suppress customers, never reassign", "suppress")
    client = _client(member)

    assert client.get(BASE).status_code == 400
    assert client.get(BASE, {"q": "   "}).status_code == 400
    assert client.get(BASE, {"q": "suppress", "limit": "0"}).status_code == 400
    assert client.get(BASE, {"q": "suppress", "limit": "51"}).status_code == 400
    assert client.get(BASE, {"q": "suppress", "limit": "1"}).status_code == 200
    assert client.get(BASE, {"q": "suppress", "extra": "1"}).status_code == 400


@pytest.mark.django_db
def test_the_route_is_get_only(tenant):
    _organization, member = tenant
    assert _client(member).post(BASE, {"q": "suppress"}, format="json").status_code == 405


@pytest.mark.django_db
def test_an_unexpected_failure_answers_the_catalog_503_not_an_html_500(tenant, monkeypatch):
    """A normal search never becomes a Django HTML 500; the last-resort guard answers JSON."""

    from organization_knowledge import wiki_catalog_views

    _organization, member = tenant

    def broken(*args, **kwargs):
        raise RuntimeError("boom with SQL and a tenant id inside")

    monkeypatch.setattr(wiki_catalog_views, "search_library", broken)
    client = _client(member)
    client.raise_request_exception = False
    response = client.get(BASE, {"q": "suppress"})
    assert response.status_code == 503
    payload = response.json()
    assert payload == {"detail": "The library search could not complete; retry.", "complete": False}
    assert "boom" not in response.content.decode()


@pytest.mark.django_db
@pytest.mark.acceptance
def test_the_route_answers_the_no_match_and_segment_shapes_instead_of_failing(tenant):
    """The two staging 500s: a pure no-match query and the word `segment` both answer 200."""

    organization, member = tenant
    _page(organization, "segment-profile", "Segment profile 001", "A mid-market property segment.")
    client = _client(member)

    empty = client.get(BASE, {"q": "zzzzqq"})
    assert empty.status_code == 200
    payload = LibrarySearchWire.model_validate(empty.json())
    assert payload.results == [] and payload.total_matches == 0

    segment = client.get(BASE, {"q": "segment"})
    assert segment.status_code == 200
    answered = LibrarySearchWire.model_validate(segment.json())
    assert [hit.title for hit in answered.results] == ["Segment profile 001"]


@pytest.mark.django_db
@pytest.mark.acceptance
def test_a_cancelled_coverage_count_answers_results_with_null_counts_not_a_503(
    tenant, monkeypatch
):
    """The staging receipt: the first query of a cold run answered 503 because a count was
    cancelled. It must answer 200 with its hits and an honest unknown coverage."""

    from django.db import DEFAULT_DB_ALIAS, connections

    from organization_knowledge import library_candidates as ls_candidates

    organization, member = tenant
    _page(organization, "suppress-customers", "Suppress customers", "suppress the contact")
    original = ls_candidates._count_entity

    def slow_entity(context_):
        with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
            cursor.execute("SELECT pg_sleep(0.4)")
        return original(context_)

    monkeypatch.setattr(ls_candidates, "COVERAGE_REQUEST_MS", 40)
    monkeypatch.setattr(ls_candidates, "_count_entity", slow_entity)
    response = _client(member).get(BASE, {"q": "suppress"})

    assert response.status_code == 200, response.content
    payload = LibrarySearchWire.model_validate(response.json())
    assert [hit.title for hit in payload.results] == ["Suppress customers"]
    assert payload.searched.coverage == "unknown"
    assert payload.searched.native_pages is None
    assert payload.searched.entity_pages is None
    assert payload.searched.other_pages is None
    # The population counts are the only thing missing; the search itself is complete.
    assert payload.searched.complete is True


@pytest.mark.django_db
def test_a_coverage_error_that_is_not_a_cancellation_answers_the_search_only_503(
    tenant, monkeypatch
):
    from django.db import OperationalError
    from psycopg import errors

    from organization_knowledge import library_candidates as ls_candidates

    _organization, member = tenant

    def broken(context_):
        try:
            raise errors.InFailedSqlTransaction("current transaction is aborted")
        except errors.InFailedSqlTransaction as cause:
            raise OperationalError("current transaction is aborted") from cause

    monkeypatch.setattr(ls_candidates, "_count_entity", broken)
    client = _client(member)
    client.raise_request_exception = False
    response = client.get(BASE, {"q": "suppress"})
    assert response.status_code == 503
    assert response.json() == {
        "detail": "The library could not be counted; retry the search.",
        "complete": False,
    }


@pytest.mark.django_db
@pytest.mark.acceptance
def test_the_word_segment_finds_a_segment_page_when_other_pages_repeat_the_word(tenant):
    """The measured staging defect: `segment` answered nothing over 414 segment pages because
    every page repeating the word scored higher than a page only filed as that kind."""

    organization, member = tenant
    for index in range(4):
        _page(
            organization,
            f"segment-note-{index}",
            f"Note {index}",
            f"The mid-market segment keeps growing; segment note {index}.",
        )
    _page(organization, "segment-profile", "Profile 001", "Filed under its own kind, no keyword.")
    BrainPage.all_objects.filter(organization=organization, slug="segment-profile").update(
        page_type="segment"
    )

    answered = _client(member).get(BASE, {"q": "segment"})
    assert answered.status_code == 200
    payload = LibrarySearchWire.model_validate(answered.json())
    titles = [hit.title for hit in payload.results]
    assert "Profile 001" in titles


@pytest.mark.django_db
@pytest.mark.acceptance
def test_the_route_returns_the_top_verified_results_of_the_matched_set(tenant):
    organization, member = tenant
    for index in range(3):
        _page(organization, f"contact-{index}", f"Contact rule {index}", "Suppress the contact.")
    response = _client(member).get(BASE, {"q": "contact"})
    assert response.status_code == 200
    payload = LibrarySearchWire.model_validate(response.json())
    # The list is bounded (top verified results); total_matches counts the matched pages.
    assert len(payload.results) <= 3
    assert payload.total_matches >= len(payload.results)
