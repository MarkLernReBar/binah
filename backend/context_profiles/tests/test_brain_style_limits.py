"""Reader tests for brain_style_limits: every unreadable state means "not set".

The banned-phrase half is asserted here as an explicit, documented absence: this
tree has no ``core.models.OrganizationProfile``, so ``words_to_avoid`` is
reported empty rather than invented from a second brand-voice store. The budget
half -- the one that reads a Context Profile -- is exercised exhaustively.
"""

from __future__ import annotations

import pytest

from context_profiles.brain_style_limits import (
    brain_style_limits_for_organization,
    normalize_banned_phrase,
    parse_word_budget,
)
from context_profiles.models import ContextProfile


def _budget_profile(organization, budget, *, slug="default", **overrides):
    values = {
        "organization": organization,
        "name": slug,
        "slug": slug,
        "is_default": True,
        "is_active": True,
        "constraints": {"email_word_budget": budget},
    }
    values.update(overrides)
    return ContextProfile.all_objects.create(**values)


@pytest.mark.django_db
def test_reads_the_budget_from_the_orgs_sole_active_default(organization):
    _budget_profile(organization, "60-120")

    limits = brain_style_limits_for_organization(organization)

    assert limits["word_budget"] == (60, 120)


@pytest.mark.django_db
def test_workspace_phrases_are_normalized_and_tenant_local(organization, organization_two):
    organization.settings = {"brand_voice": {"words_to_avoid": ["Circle back!", "circle back"]}}
    organization.save(update_fields=["settings"])
    _budget_profile(organization, "60-120")
    limits = brain_style_limits_for_organization(organization)
    assert limits == {"words_to_avoid": ["circle back"], "word_budget": (60, 120)}
    assert brain_style_limits_for_organization(organization_two)["words_to_avoid"] == []


@pytest.mark.django_db
def test_missing_profile_means_not_set(organization):
    limits = brain_style_limits_for_organization(organization)

    assert limits == {"words_to_avoid": [], "word_budget": None}


@pytest.mark.django_db
def test_unresolved_organization_means_not_set():
    assert brain_style_limits_for_organization(None) == {
        "words_to_avoid": [],
        "word_budget": None,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("budget", ["abc", "120-60", "60", "60..120", "", 60, None, "60 -"])
def test_malformed_budget_means_not_set(organization, budget):
    _budget_profile(organization, budget)

    assert brain_style_limits_for_organization(organization)["word_budget"] is None


@pytest.mark.django_db
def test_ambiguous_active_defaults_mean_not_set(organization):
    first = _budget_profile(organization, "60-120", slug="first")
    second = _budget_profile(organization, "80-140", slug="second", is_default=False)
    # save() demotes every sibling default, so two live defaults can only be
    # forced past it -- the same route the selector tests take.
    ContextProfile.all_objects.filter(id__in=[first.id, second.id]).update(is_default=True)

    assert brain_style_limits_for_organization(organization)["word_budget"] is None


@pytest.mark.django_db
def test_inactive_default_is_not_used(organization):
    _budget_profile(organization, "60-120", is_active=False)

    assert brain_style_limits_for_organization(organization)["word_budget"] is None


@pytest.mark.django_db
def test_non_default_profile_is_not_used(organization):
    _budget_profile(organization, "60-120", is_default=False)

    assert brain_style_limits_for_organization(organization)["word_budget"] is None


@pytest.mark.django_db
def test_limits_never_leak_across_tenants(organization, organization_two):
    _budget_profile(organization, "60-120")

    other = brain_style_limits_for_organization(organization_two)

    assert other == {"words_to_avoid": [], "word_budget": None}


def test_parse_word_budget_is_strict_and_inclusive():
    assert parse_word_budget("60-120") == (60, 120)
    assert parse_word_budget(" 60 - 120 ") == (60, 120)
    assert parse_word_budget("60-60") == (60, 60)
    for malformed in ("120-60", "abc", "60-", "-120", "60-120-240", "", 60, None, ["60", "120"]):
        assert parse_word_budget(malformed) is None


def test_normalize_banned_phrase_is_case_and_punctuation_tolerant():
    assert normalize_banned_phrase("Let's Circle Back!") == "let s circle back"
    assert normalize_banned_phrase("  touch   base ") == "touch base"
    assert normalize_banned_phrase("!!!") == ""
    assert normalize_banned_phrase(None) == ""
