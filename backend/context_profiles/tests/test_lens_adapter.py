"""The Organization Knowledge lens adapter: what it resolves, and for whom.

The boundary this adapter registers into
(``organization_knowledge.context_profile_lenses``) is composed by the
Organization Knowledge app. That app is not importable in this checkout yet --
its ``ready()`` reaches a ``tenancy`` helper this tree does not publish -- so this
suite declares the boundary's two-name contract as a stand-in module and
registers against it. The stand-in is the contract, not a mock of the resolver:
``ResolvedContextProfileLens`` here has the same five fields, and the registry
records the callable so the test can drive it.

What the adapter itself owns, and what is asserted:

* only ACTIVE profiles of the CALLED organization resolve -- a foreign
  organization's profile and an inactive one both answer ``None``;
* a UUID reference and a slug reference both resolve, and an unknown one does
  not;
* the lens it publishes is the server-compiled ``context-profile-lens.v1``
  document, at the profile's current contract revision.
"""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass
from typing import Any, Mapping

import pytest

from context_profiles.models import ContextProfile
from context_profiles.organization_knowledge import (
    register_organization_knowledge_profile_lens,
    resolve_organization_knowledge_profile_lens,
)
from context_profiles.selectors import context_profile_selection_lens


@dataclass(frozen=True)
class _Lens:
    """The boundary's published result shape, field for field."""

    id: str
    slug: str
    name: str
    revision: int
    selection_lens: Mapping[str, Any]


@pytest.fixture
def boundary(monkeypatch):
    """Install the two-name boundary contract and return its registry."""

    registered: dict[str, Any] = {}
    module = types.ModuleType("organization_knowledge.context_profile_lenses")
    module.ResolvedContextProfileLens = _Lens
    module.register_context_profile_lens_resolver = (
        lambda resolver: registered.update(resolver=resolver)
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return registered


def _profile(organization, **overrides) -> ContextProfile:
    values = {
        "organization": organization,
        "name": "Field Service Motion",
        "slug": "field-service-motion",
        "is_active": True,
    }
    values.update(overrides)
    return ContextProfile.all_objects.create(**values)


@pytest.mark.django_db
def test_registration_installs_this_apps_resolver(boundary):
    register_organization_knowledge_profile_lens()

    assert boundary["resolver"] is resolve_organization_knowledge_profile_lens


@pytest.mark.django_db
def test_a_slug_reference_resolves_the_lens_at_the_current_revision(
    organization, organization_two, boundary
):
    profile = _profile(organization)

    lens = resolve_organization_knowledge_profile_lens(organization, profile.slug)

    assert lens is not None
    assert lens.id == str(profile.id)
    assert lens.slug == profile.slug
    assert lens.name == profile.name
    assert lens.revision == profile.contract_version
    assert lens.selection_lens == context_profile_selection_lens(profile)
    assert lens.selection_lens["schema_version"] == "context-profile-lens.v1"


@pytest.mark.django_db
def test_a_uuid_reference_resolves_the_same_lens(organization, boundary):
    profile = _profile(organization)

    by_uuid = resolve_organization_knowledge_profile_lens(organization, str(profile.id))

    assert by_uuid is not None
    assert by_uuid.id == str(profile.id)
    assert by_uuid.slug == profile.slug


@pytest.mark.django_db
def test_another_organizations_profile_is_indistinguishable_from_a_missing_one(
    organization, organization_two, boundary
):
    def resolve(org, ref):
        return resolve_organization_knowledge_profile_lens(org, ref)

    foreign = _profile(organization_two, slug="foreign-profile")

    assert resolve(organization, str(foreign.id)) is None
    assert resolve(organization, foreign.slug) is None
    assert resolve(organization, "no-such-profile") is None


@pytest.mark.django_db
def test_an_inactive_profile_does_not_resolve(organization, boundary):
    profile = _profile(organization, is_active=False)

    assert resolve_organization_knowledge_profile_lens(organization, profile.slug) is None


@pytest.mark.django_db
def test_the_revision_tracks_the_contract_not_the_lens_edit(organization, boundary):
    """A contract change advances the revision the lens publishes.

    ``contract_version`` is what rides into knowledge access receipts, so a lens
    read that returned a stale revision would make replay evidence disagree with
    the profile it came from.
    """

    profile = _profile(organization)
    assert resolve_organization_knowledge_profile_lens(organization, profile.slug).revision == 1

    profile.instructions = "Operator edit to a contract field"
    profile.save()

    assert resolve_organization_knowledge_profile_lens(organization, profile.slug).revision == 2
