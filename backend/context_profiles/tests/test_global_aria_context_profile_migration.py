from __future__ import annotations

from copy import deepcopy
from importlib import import_module

import pytest
from django.db import DEFAULT_DB_ALIAS

from context_profiles.models import ContextProfile, default_launch_requirements
from context_profiles.provisioning import ensure_default_context_profile


class _SchemaEditorStub:
    """Just enough of a schema editor for a migration's alias read.

    Migrations 0004 and 0005 qualify their managers with
    ``schema_editor.connection.alias``, so passing ``None`` raises
    AttributeError before any ORM access is reached. This stub is the same
    shape the 0098 proof already uses at
    test_refill_lane_sender_source.py:55-61 and the one #1906 added at
    test_single_lane_db_vertical.py:156.
    """

    class _Connection:
        vendor = "postgresql"
        alias = DEFAULT_DB_ALIAS

    connection = _Connection()


V1_SURFACES = ["sequence_builder", "content_generation"]
V1_METADATA = {
    "provisioned_by": "context_profiles.provisioning.ensure_default_context_profile",
    "provisioning_contract": "context-profile-default.v1",
    "rationale": (
        "Platform baseline so a freshly provisioned organization can pass "
        "strict Context Profile selection and launch readiness without an "
        "operator hand-authoring the launch contract."
    ),
    "surface_binding_rule": (
        "A surface qualifies iff its caller populates context['organization_knowledge']."
    ),
    "authored_prompt_content": (
        "none: description, instructions, constraints and source_overrides "
        "are left at their model defaults because the context pack renderer "
        "emits description and instructions into the model prompt."
    ),
}


class _Apps:
    @staticmethod
    def get_model(app_label: str, model_name: str):
        assert (app_label, model_name) == ("context_profiles", "ContextProfile")
        return ContextProfile


def _baseline_values(organization) -> dict:
    return {
        "organization": organization,
        "name": "Organization Default",
        "slug": "organization-default",
        "description": "",
        "profile_type": "general",
        "applies_to_surfaces": deepcopy(V1_SURFACES),
        "applies_to_engines": [],
        "launch_requirements": default_launch_requirements(),
        "contract_version": 1,
        "instructions": "",
        "constraints": {},
        "source_overrides": {},
        "metadata": deepcopy(V1_METADATA),
        "is_default": True,
        "is_active": True,
        "created_by": None,
        "updated_by": None,
    }


def _snapshot(profile: ContextProfile) -> dict:
    return {
        field.attname: deepcopy(getattr(profile, field.attname))
        for field in ContextProfile._meta.concrete_fields
    }


def _run_forward() -> None:
    migration = import_module(
        "context_profiles.migrations.0004_global_aria_organization_knowledge"
    )
    migration.forward(_Apps(), _SchemaEditorStub())


@pytest.mark.django_db(transaction=True)
def test_migration_appends_global_aria_and_advances_revision_exactly_once(organization):
    profile = ContextProfile.all_objects.create(**_baseline_values(organization))
    before = _snapshot(ContextProfile.all_objects.get(pk=profile.pk))

    _run_forward()

    migrated = ContextProfile.all_objects.get(pk=profile.pk)
    after = _snapshot(migrated)
    assert migrated.applies_to_surfaces == [
        "sequence_builder",
        "content_generation",
        "aria_platform",
    ]
    assert migrated.contract_version == 2
    assert {
        key: value
        for key, value in after.items()
        if key not in {"applies_to_surfaces", "contract_version"}
    } == {
        key: value
        for key, value in before.items()
        if key not in {"applies_to_surfaces", "contract_version"}
    }

    _run_forward()

    assert _snapshot(ContextProfile.all_objects.get(pk=profile.pk)) == after


@pytest.mark.parametrize(
    ("field", "replacement"),
    (
        ("name", "Operator Default"),
        ("slug", "operator-default"),
        ("description", "Operator-authored description"),
        ("profile_type", "motion"),
        ("applies_to_surfaces", ["content_generation", "sequence_builder"]),
        ("applies_to_engines", ["outbound_engine"]),
        ("launch_requirements", {"operator": "owned"}),
        ("contract_version", 2),
        ("instructions", "Operator-authored instructions"),
        ("constraints", {"operator": "owned"}),
        ("source_overrides", {"operator": "owned"}),
        ("metadata", {**V1_METADATA, "operator": "owned"}),
        ("is_default", False),
        ("is_active", False),
        ("created_by", "user"),
        ("updated_by", "user"),
    ),
)
@pytest.mark.django_db(transaction=True)
def test_migration_preserves_every_near_match_byte_identically(
    organization,
    actor,
    field,
    replacement,
):
    values = _baseline_values(organization)
    values[field] = actor if replacement == "user" else deepcopy(replacement)
    profile = ContextProfile.all_objects.create(**values)
    before = _snapshot(ContextProfile.all_objects.get(pk=profile.pk))

    _run_forward()

    assert _snapshot(ContextProfile.all_objects.get(pk=profile.pk)) == before


# ---------------------------------------------------------------------------
# 0005 — research_engine, and the two baseline populations it has to reach.
# ---------------------------------------------------------------------------

V2_SURFACES = [*V1_SURFACES, "aria_platform"]
V3_SURFACES = [*V2_SURFACES, "research_engine"]


def _pre_v3_metadata(provisioning_contract: str) -> dict:
    """A pre-0005 baseline. The contract string is the only thing that varies."""

    return {**V1_METADATA, "provisioning_contract": provisioning_contract}


# Population A: created before the v2 bump and advanced by 0004, which moved the
# surfaces and the revision but left the metadata reading v1.
POPULATION_A = {
    "contract_version": 2,
    "metadata": _pre_v3_metadata("context-profile-default.v1"),
}
# Population B: created by the provisioner since the v2 bump. Never migrated, so
# it still sits at the model-default revision of 1.
POPULATION_B = {
    "contract_version": 1,
    "metadata": _pre_v3_metadata("context-profile-default.v2"),
}
POPULATIONS = {"a": POPULATION_A, "b": POPULATION_B}


def _v2_baseline_values(organization, population: dict) -> dict:
    """An untouched post-0004 baseline in one of its two real field shapes."""

    values = _baseline_values(organization)
    values["applies_to_surfaces"] = deepcopy(V2_SURFACES)
    values["contract_version"] = population["contract_version"]
    values["metadata"] = deepcopy(population["metadata"])
    return values


def _run_forward_0005() -> None:
    migration = import_module("context_profiles.migrations.0005_research_engine_surface")
    migration.forward(_Apps(), _SchemaEditorStub())


@pytest.mark.django_db(transaction=True)
def test_0005_advances_both_populations_and_stays_idempotent_across_them(
    organization,
    organization_two,
):
    """Both real baseline shapes advance, and neither is re-caught on a re-run.

    Seeded on two organizations rather than one because a second row with
    ``is_default=True`` would be demoted by ``ContextProfile.save()`` and would
    collide on the reserved slug, so a single tenant cannot hold both shapes.

    The re-run half is the part that earns its keep. Population B lands on
    ``contract_version=2``, which is population A's *pre*-state value, so a
    filter keyed on the revision alone would mistake a row it just wrote for one
    it had not reached yet and increment it twice. Only the four-item
    ``applies_to_surfaces`` closes both branches. A double-forward over
    population A on its own would pass while leaving that entirely untested.
    """

    profile_a = ContextProfile.all_objects.create(
        **_v2_baseline_values(organization, POPULATION_A)
    )
    profile_b = ContextProfile.all_objects.create(
        **_v2_baseline_values(organization_two, POPULATION_B)
    )
    before_a = _snapshot(ContextProfile.all_objects.get(pk=profile_a.pk))
    before_b = _snapshot(ContextProfile.all_objects.get(pk=profile_b.pk))

    _run_forward_0005()

    migrated_a = ContextProfile.all_objects.get(pk=profile_a.pk)
    migrated_b = ContextProfile.all_objects.get(pk=profile_b.pk)

    # Both reach the same surface list and the same corrected metadata.
    assert migrated_a.applies_to_surfaces == V3_SURFACES
    assert migrated_b.applies_to_surfaces == V3_SURFACES
    assert migrated_a.metadata == migrated_b.metadata
    assert migrated_a.metadata["provisioning_contract"] == "context-profile-default.v3"

    # The revision counts edits to the row, so the two legitimately diverge.
    assert migrated_a.contract_version == 3
    assert migrated_b.contract_version == 2

    after_a = _snapshot(migrated_a)
    after_b = _snapshot(migrated_b)
    changed = {"applies_to_surfaces", "contract_version", "metadata"}
    for before, after in ((before_a, after_a), (before_b, after_b)):
        assert {k: v for k, v in after.items() if k not in changed} == {
            k: v for k, v in before.items() if k not in changed
        }

    _run_forward_0005()

    assert _snapshot(ContextProfile.all_objects.get(pk=profile_a.pk)) == after_a
    assert _snapshot(ContextProfile.all_objects.get(pk=profile_b.pk)) == after_b


@pytest.mark.django_db(transaction=True)
def test_0005_is_a_no_op_on_a_baseline_that_already_carries_the_surface(organization):
    """A row already bound to research_engine is not touched, whatever its shape.

    Guards the case an operator or an earlier partial run could produce: the
    surface is present but the revision still matches a population filter.
    """

    values = _v2_baseline_values(organization, POPULATION_A)
    values["applies_to_surfaces"] = deepcopy(V3_SURFACES)
    profile = ContextProfile.all_objects.create(**values)
    before = _snapshot(ContextProfile.all_objects.get(pk=profile.pk))

    _run_forward_0005()

    assert _snapshot(ContextProfile.all_objects.get(pk=profile.pk)) == before


@pytest.mark.django_db(transaction=True)
def test_migrated_baseline_is_indistinguishable_from_a_freshly_provisioned_one(
    organization,
    organization_two,
):
    """The invariant 0004 broke, asserted so it cannot break again.

    ``0004`` advanced the surfaces and the revision but left
    ``metadata["provisioning_contract"]`` reading v1, so a migrated row and a
    row the provisioner had just written disagreed about their own contract.
    That divergence is what forced 0005 to carry a two-branch filter.

    ``contract_version`` is deliberately excluded: it counts edits to a row, so
    a migrated row outranking a fresh one is correct rather than drift.

    This test is expected to go red the next time ``PROVISIONING_CONTRACT`` is
    bumped without a migration landing alongside it. That is the point.
    """

    migrated = ContextProfile.all_objects.create(
        **_v2_baseline_values(organization, POPULATION_A)
    )
    _run_forward_0005()
    migrated.refresh_from_db()

    provisioned, created = ensure_default_context_profile(organization=organization_two)

    assert created is True
    assert migrated.metadata == provisioned.metadata
    assert migrated.applies_to_surfaces == provisioned.applies_to_surfaces


@pytest.mark.parametrize("population_key", sorted(POPULATIONS))
@pytest.mark.parametrize(
    ("field", "replacement"),
    (
        ("name", "Operator Default"),
        ("slug", "operator-default"),
        ("description", "Operator-authored description"),
        ("profile_type", "motion"),
        ("applies_to_surfaces", ["aria_platform", "content_generation", "sequence_builder"]),
        ("applies_to_engines", ["outbound_engine"]),
        ("launch_requirements", {"operator": "owned"}),
        ("contract_version", 7),
        ("instructions", "Operator-authored instructions"),
        ("constraints", {"operator": "owned"}),
        ("source_overrides", {"operator": "owned"}),
        ("metadata", "operator-owned-metadata"),
        ("is_default", False),
        ("is_active", False),
        ("created_by", "user"),
        ("updated_by", "user"),
    ),
)
@pytest.mark.django_db(transaction=True)
def test_0005_preserves_every_near_match_byte_identically(
    organization,
    actor,
    population_key,
    field,
    replacement,
):
    """Each near-match is checked against both branches, not just one.

    Two branches carry twice the surface area for the exact-match filter to
    leak: a near-match that one branch correctly rejects can still be swept up
    by the other.
    """

    values = _v2_baseline_values(organization, POPULATIONS[population_key])
    if replacement == "user":
        values[field] = actor
    elif replacement == "operator-owned-metadata":
        values[field] = {**values["metadata"], "operator": "owned"}
    else:
        values[field] = deepcopy(replacement)
    profile = ContextProfile.all_objects.create(**values)
    before = _snapshot(ContextProfile.all_objects.get(pk=profile.pk))

    _run_forward_0005()

    assert _snapshot(ContextProfile.all_objects.get(pk=profile.pk)) == before


@pytest.mark.parametrize(
    ("provisioning_contract", "contract_version"),
    (
        # Population A's metadata sitting at population B's revision.
        ("context-profile-default.v1", 1),
        # Population B's metadata sitting at population A's revision.
        ("context-profile-default.v2", 2),
    ),
)
@pytest.mark.django_db(transaction=True)
def test_0005_rejects_metadata_and_revision_crossed_between_branches(
    organization,
    provisioning_contract,
    contract_version,
):
    """The pairing is the filter, not the two fields independently.

    This is the specific way a two-branch filter leaks where a one-branch filter
    cannot. Each field below is individually a legitimate baseline value — v1
    metadata is population A's, ``contract_version=1`` is population B's — so a
    filter that ORed the fields separately rather than ORing the two matched
    pairs would sweep up a row that never came from either population. Neither
    crossed combination describes a row the platform has ever written, so
    neither may be touched.
    """

    values = _v2_baseline_values(organization, POPULATION_A)
    values["contract_version"] = contract_version
    values["metadata"] = _pre_v3_metadata(provisioning_contract)
    profile = ContextProfile.all_objects.create(**values)
    before = _snapshot(ContextProfile.all_objects.get(pk=profile.pk))

    _run_forward_0005()

    assert _snapshot(ContextProfile.all_objects.get(pk=profile.pk)) == before
