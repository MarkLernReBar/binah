"""Actual command/transaction regressions; root executes on its serialized clone."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import StringIO
import hashlib
import json
from threading import Event
from uuid import UUID

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections
import pytest

from context_profiles.baseline_rollout import (
    apply_platform_baseline_activation,
    plan_platform_baseline_activation,
)
from context_profiles.models import ContextProfile, default_launch_requirements
from context_profiles.provisioning import ensure_default_context_profile, context_profile_write_unit


def _baseline(organization, revision=1, population="canonical"):
    from context_profiles.provisioning import provisioned_field_values

    values = (
        _historical_values(organization, legacy=True)
        if population == "legacy"
        else provisioned_field_values(organization)
    )
    profile = ContextProfile.all_objects.create(**values)
    ContextProfile.all_objects.filter(pk=profile.pk).update(contract_version=revision)
    profile.refresh_from_db()
    return profile


def _rows(org):
    return deepcopy(
        list(ContextProfile._base_manager.filter(organization=org).order_by("id").values())
    )


def _run(organization, *args):
    out = StringIO()
    call_command(
        "create_context_profile",
        "--operation",
        "activate-platform-baseline",
        "--org-id",
        str(organization.pk),
        *args,
        stdout=out
    )
    lines = [
        line
        for line in out.getvalue().splitlines()
        if line.startswith("CONTEXT_PROFILE_BASELINE_ROLLOUT_JSON=")
    ]
    assert len(lines) == 1
    return json.loads(lines[0].split("=", 1)[1])


@pytest.mark.django_db
@pytest.mark.acceptance
@pytest.mark.parametrize("revision,population", [(1, "canonical"), (2, "canonical"), (3, "canonical"), (3, "legacy")])
def test_activation_exact_populations_preserve_old_rows_and_replay(
    organization, settings, revision, population
):
    """Activation keeps the old row, its revision and its content, and replays free.

    The source also pinned a saved SEQUENCE's ``context_profile`` binding across
    activation (``sequences.context_binding``). That app is not in this tree, so
    the sequence half travels with the sequences extraction; everything this app
    owns -- the predecessor row, its revision, its content, the plan/apply/replay
    contract -- is asserted here.
    """

    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    predecessor = _baseline(organization, revision, population)
    before = _rows(organization)
    planned = _run(organization)  # New operation defaults to nonwriting plan.
    assert planned["status"] == "planned" and not planned["writes_performed"]
    if population == "legacy":
        assert planned["schema_version"] == "context_profile_baseline_rollout.v2"
        assert planned["recognition"] == _LEGACY_RECOGNITION
    else:
        assert planned["schema_version"] == "context_profile_baseline_rollout.v1"
        assert "recognition" not in planned
    assert _rows(organization) == before
    assert _run(organization, "--plan")["plan_sha256"] == planned["plan_sha256"]
    applied = _run(organization, "--apply", "--expected-plan-sha256", planned["plan_sha256"])
    assert applied["status"] == "applied"
    assert applied["changes"] == {
        "profiles_created": 1,
        "defaults_demoted": 1,
        "existing_contract_revisions_changed": 0,
    }
    assert not applied["gate_enabled"]
    assert applied["deployment_proof"] == "external_precondition_not_verified_by_command"
    predecessor.refresh_from_db()
    old = next(row for row in _rows(organization) if row["id"] == predecessor.pk)
    assert old == {**before[0], "is_default": False}
    successor = ContextProfile.all_objects.get(
        organization=organization, slug="organization-default-authoring"
    )
    assert successor.contract_version == 1 and successor.is_default
    provenance = successor.metadata["baseline_activation"]
    assert provenance["matcher_version"] == (
        _LEGACY_RECOGNITION["matcher_version"] if population == "legacy"
        else "context-profile-baseline-matcher.v1"
    )
    assert provenance.get("population") == (
        _LEGACY_RECOGNITION["population"] if population == "legacy" else None
    )
    assert applied["schema_version"] == planned["schema_version"]
    assert applied.get("recognition") == planned.get("recognition")
    assert successor.launch_requirements["authoring_required_context_source_keys"] == []
    assert successor.launch_requirements["required_context_source_keys"] == [
        "organization_knowledge"
    ]
    after = _rows(organization)
    replay = _run(organization, "--apply", "--expected-plan-sha256", planned["plan_sha256"])
    assert replay["status"] == "already_active" and not replay["writes_performed"]
    assert replay["schema_version"] == planned["schema_version"]
    assert replay.get("recognition") == planned.get("recognition")
    assert replay["changes"] == {
        "profiles_created": 0,
        "defaults_demoted": 0,
        "existing_contract_revisions_changed": 0,
    }
    assert _rows(organization) == after


@pytest.mark.django_db
@pytest.mark.parametrize(
    "field,value",
    [
        ("name", "Custom"),
        ("slug", "custom"),
        ("description", "Authored"),
        ("profile_type", "motion"),
        ("instructions", "Authored"),
        ("constraints", {"a": 1}),
        ("source_overrides", {"custom": True}),
        ("metadata", {}),
        ("contract_version", 4),
        ("applies_to_engines", ["outbound_engine"]),
        ("applies_to_surfaces", []),
        ("is_active", False),
        ("is_default", False),
        ("dimension_filters", {"include": {}, "exclude": {}, "inherit_unscoped": False}),
        (
            "source_rules",
            {"eligible": [], "required": [], "suppressed": ["source_type:custom"], "weights": {}},
        ),
        ("conflict_policy", {"on_unresolved": "deny", "precedence": []}),
        (
            "launch_requirements",
            {**default_launch_requirements(), "required_context_source_keys": []},
        ),
    ],
)
def test_activation_refuses_custom_fields_without_repair(organization, settings, field, value):
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    profile = _baseline(organization)
    ContextProfile.all_objects.filter(pk=profile.pk).update(**{field: value})
    before = _rows(organization)
    plan = plan_platform_baseline_activation(organization=organization)
    assert plan.status == "refused"
    assert plan.reason_code in {"custom_default", "no_platform_baseline"}
    assert _rows(organization) == before


@pytest.mark.django_db
def test_activation_refuses_actor_customization_and_ambiguous_default(
    organization, django_user_model, settings
):
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    actor = django_user_model.objects.create_user("baseline-actor", "actor@example.com", "pw")
    profile = _baseline(organization)
    ContextProfile.all_objects.filter(pk=profile.pk).update(updated_by=actor)
    assert (
        plan_platform_baseline_activation(organization=organization).reason_code == "custom_default"
    )
    ContextProfile.all_objects.filter(pk=profile.pk).update(updated_by=None)
    other = ContextProfile.all_objects.create(organization=organization, name="Other", slug="other")
    ContextProfile.all_objects.filter(pk=other.pk).update(is_default=True)
    assert (
        plan_platform_baseline_activation(organization=organization).reason_code
        == "ambiguous_default"
    )


@pytest.mark.django_db
def test_activation_stale_plan_and_reserved_slot_are_not_adopted(organization, settings):
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    profile = _baseline(organization)
    plan = plan_platform_baseline_activation(organization=organization)
    profile.instructions = "Changed since plan"
    profile.save()
    before = _rows(organization)
    receipt = apply_platform_baseline_activation(
        organization=organization, expected_plan_sha256=plan.plan_sha256
    )
    assert receipt.status == "refused" and _rows(organization) == before
    ContextProfile.all_objects.create(
        organization=organization, name="Collision", slug="organization-default-authoring"
    )
    before = _rows(organization)
    receipt = apply_platform_baseline_activation(
        organization=organization, expected_plan_sha256=plan.plan_sha256
    )
    assert receipt.reason_code == "successor_collision" and _rows(organization) == before


@pytest.mark.django_db
@pytest.mark.parametrize("mutation", ["successor", "predecessor", "new_default"])
@pytest.mark.parametrize("revision,population", [(1, "canonical"), (3, "legacy")])
def test_activation_replay_refuses_changed_after_state(organization, settings, mutation, revision, population):
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    predecessor = _baseline(organization, revision, population)
    plan = plan_platform_baseline_activation(organization=organization)
    first = apply_platform_baseline_activation(
        organization=organization, expected_plan_sha256=plan.plan_sha256
    )
    assert first.status == "applied"
    if mutation == "new_default":
        ContextProfile.all_objects.create(
            organization=organization, name="New default", slug="new-default", is_default=True
        )
    else:
        row_id = predecessor.pk if mutation == "predecessor" else first.successor.id
        ContextProfile.all_objects.filter(pk=row_id).update(instructions="Customized")
    before = _rows(organization)
    receipt = apply_platform_baseline_activation(
        organization=organization, expected_plan_sha256=plan.plan_sha256
    )
    assert receipt.reason_code == "baseline_changed"
    assert _rows(organization) == before


@pytest.mark.django_db
@pytest.mark.parametrize("revision,population", [(1, "canonical"), (3, "legacy")])
def test_activation_wrong_hash_org_and_atomic_insert_failure(
    organization, organization_two, settings, monkeypatch, revision, population
):
    from django.db.models.query import QuerySet

    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    _baseline(organization, revision, population)
    _baseline(organization_two, revision, population)
    plan = plan_platform_baseline_activation(organization=organization)
    assert (
        apply_platform_baseline_activation(
            organization=organization_two, expected_plan_sha256=plan.plan_sha256
        ).reason_code
        == "plan_mismatch"
    )
    before = _rows(organization)
    original = QuerySet.bulk_create

    def fail_successor(queryset, objs, **kwargs):
        if queryset.model is ContextProfile:
            raise RuntimeError("deliberate successor insert failure")
        return original(queryset, objs, **kwargs)

    monkeypatch.setattr(QuerySet, "bulk_create", fail_successor)
    with pytest.raises(RuntimeError, match="deliberate successor"):
        apply_platform_baseline_activation(
            organization=organization, expected_plan_sha256=plan.plan_sha256
        )
    assert _rows(organization) == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    "args,reason",
    [
        (["--apply"], "invalid_plan_hash"),
        (["--apply", "--expected-plan-sha256", "A" * 64], "invalid_plan_hash"),
        (["--plan", "--apply"], "invalid_mode"),
        (["--plan", "--expected-plan-sha256", "a" * 64], "invalid_mode"),
    ],
)
def test_activation_command_refusal_has_one_closed_receipt(organization, settings, args, reason):
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    _baseline(organization)
    before = _rows(organization)
    out = StringIO()
    with pytest.raises(CommandError, match=reason):
        call_command(
            "create_context_profile",
            "--operation",
            "activate-platform-baseline",
            "--org-id",
            str(organization.pk),
            *args,
            stdout=out
        )
    lines = out.getvalue().splitlines()
    assert len(lines) == 1
    receipt = json.loads(lines[0].split("=", 1)[1])
    assert receipt["status"] == "refused" and receipt["reason_code"] == reason
    assert receipt["writes_performed"] is False
    assert _rows(organization) == before


@pytest.mark.django_db
def test_activation_refuses_fleet_and_generic_hash_flag(organization):
    with pytest.raises(CommandError, match="invalid_selection"):
        call_command(
            "create_context_profile", operation="activate-platform-baseline", all_orgs=True
        )
    with pytest.raises(CommandError, match="only valid for activation"):
        call_command(
            "create_context_profile", org_slugs=[organization.slug], expected_plan_sha256="a" * 64
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("revision,population", [(1, "canonical"), (3, "legacy")])
def test_activation_and_default_insertion_are_serialized(organization, settings, revision, population):
    from context_profiles.serializers import ContextProfileSerializer

    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    predecessor = _baseline(organization, revision, population)
    plan = plan_platform_baseline_activation(organization=organization)
    locked, attempted, released = Event(), Event(), Event()

    def insert_default():
        close_old_connections()
        try:
            with context_profile_write_unit(organization_id=organization.pk):
                locked.set()
                assert attempted.wait(5)
                writer = ContextProfileSerializer(
                    data={"name": "Chosen", "slug": "chosen", "is_default": True}
                )
                assert writer.is_valid(), writer.errors
                writer.save(organization=organization)
            released.set()
        finally:
            close_old_connections()

    def apply_stale_plan():
        close_old_connections()
        try:
            assert locked.wait(5)
            attempted.set()
            receipt = apply_platform_baseline_activation(
                organization=organization, expected_plan_sha256=plan.plan_sha256
            )
            assert released.wait(5)
            return receipt
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        insertion = pool.submit(insert_default)
        activation = pool.submit(apply_stale_plan)
        insertion.result(timeout=15)
        receipt = activation.result(timeout=15)
    assert receipt.status == "refused"
    assert list(
        ContextProfile.all_objects.filter(organization=organization, is_default=True).values_list(
            "slug", flat=True
        )
    ) == ["chosen"]
    assert not ContextProfile.all_objects.filter(
        organization=organization, slug="organization-default-authoring"
    ).exists()
    predecessor.refresh_from_db()
    assert predecessor.contract_version == revision


@pytest.mark.django_db(transaction=True)
def test_concurrent_fresh_provisioning_creates_one_default(organization, settings):
    from threading import Barrier

    settings.COLLABORATIVE_AUTHORING_ENABLED = True
    barrier = Barrier(2)

    def provision():
        close_old_connections()
        try:
            barrier.wait(5)
            profile, created = ensure_default_context_profile(organization=organization)
            return profile.pk, created
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: provision(), range(2)))
    assert len({item[0] for item in results}) == 1
    assert sorted(item[1] for item in results) == [False, True]
    assert ContextProfile.all_objects.filter(organization=organization, is_default=True).count() == 1


def test_pure_rollout_exact_matcher_and_plan_hash_have_no_random_identity():
    from uuid import uuid4
    from users.models import Organization
    from context_profiles.baseline_rollout import _plan, _untouched
    from context_profiles.provisioning import provisioned_field_values

    org = Organization(id=uuid4(), name="Pure", slug="pure")
    profile = ContextProfile(**provisioned_field_values(org))
    for revision in (1, 2, 3):
        profile.contract_version = revision
        assert _untouched(profile, org)
        first, second = _plan(org, [profile]), _plan(org, [profile])
        assert first.status == "planned" and first.plan_sha256 == second.plan_sha256
        assert first.predecessor.contract_revision == revision
        assert set(first.model_dump()) == {
            "schema_version",
            "command",
            "operation",
            "mode",
            "organization_id",
            "organization_slug",
            "status",
            "reason_code",
            "plan_sha256",
            "expected_plan_sha256",
            "predecessor",
            "successor",
            "planned_successor_slug",
            "target_launch_schema_version",
            "gate_enabled",
            "writes_performed",
            "changes",
            "deployment_proof",
        }
    profile.metadata["custom"] = True
    assert not _untouched(profile, org)
    assert _plan(org, [profile]).reason_code == "custom_default"


def test_pure_rollout_replay_requires_exact_provenance_and_result():
    from uuid import uuid4
    from users.models import Organization
    from context_profiles.baseline_rollout import MATCHER_VERSION, _content, _digest, _plan, _replay
    from context_profiles.provisioning import (
        provisioned_field_values,
        authoring_provisioned_field_values,
    )

    org = Organization(id=uuid4(), name="Pure", slug="pure")
    predecessor = ContextProfile(**provisioned_field_values(org))
    plan = _plan(org, [predecessor])
    successor = ContextProfile(**authoring_provisioned_field_values(org))
    assert (
        _replay(org, [predecessor, successor], plan.plan_sha256).reason_code
        == "successor_collision"
    )
    successor.metadata["baseline_activation"] = {
        "matcher_version": MATCHER_VERSION,
        "plan_sha256": plan.plan_sha256,
        "predecessor_id": str(predecessor.pk),
        "predecessor_revision": predecessor.contract_version,
        "predecessor_contract_sha256": _digest(_content(predecessor)),
    }
    predecessor.is_default = False
    assert _replay(org, [predecessor, successor], plan.plan_sha256).status == "already_active"
    predecessor.instructions = "Later edit"
    assert (
        _replay(org, [predecessor, successor], plan.plan_sha256).reason_code == "baseline_changed"
    )


# Literal historical content, independent of the current provisioner and matcher.
# Metadata is the whole 0005 population A value; this observed expanded shape is
# deliberately not asserted to be a migration output or proof of its writer.
_HISTORICAL_CONTENT = {
    "name": "Organization Default",
    "slug": "organization-default",
    "description": "",
    "profile_type": "general",
    "applies_to_surfaces": [
        "sequence_builder", "content_generation", "aria_platform", "research_engine",
    ],
    "applies_to_engines": [],
    "launch_requirements": {
        "schema_version": "context-profile-launch.v2",
        "required_context_source_keys": ["organization_knowledge"],
        "knowledge_context": {
            "interface_identity": "organization_knowledge.knowledge.operational-context",
            "version": "v1",
            "operation": "prepare_context",
            "intent": "Use accepted, cited organization knowledge.",
            "evidence_policy": {"accepted_only": True, "include_predictions": False},
            "time_horizon_seconds": 86400,
            "budgets": {
                "max_objects": 100, "max_depth": 3, "max_live_reads": 8,
                "max_latency_ms": 10000, "max_cost_usd": 1.0, "max_context_tokens": 12000,
            },
            "source_weights": {},
        },
    },
    "dimension_filters": {"include": {}, "exclude": {}, "inherit_unscoped": True},
    "source_rules": {"eligible": [], "required": [], "suppressed": [], "weights": {}},
    "conflict_policy": {"on_unresolved": "return_partial", "precedence": ["freshness", "weight"]},
    "instructions": "",
    "constraints": {},
    "source_overrides": {},
    "metadata": {
        "provisioned_by": "context_profiles.provisioning.ensure_default_context_profile",
        "provisioning_contract": "context-profile-default.v1",
        "rationale": (
            "Platform baseline so a freshly provisioned organization can pass "
            "strict Context Profile selection and launch readiness without an "
            "operator hand-authoring the launch contract."
        ),
        "surface_binding_rule": "A surface qualifies iff its caller populates context['organization_knowledge'].",
        "authored_prompt_content": (
            "none: description, instructions, constraints and source_overrides "
            "are left at their model defaults because the context pack renderer "
            "emits description and instructions into the model prompt."
        ),
    },
    "is_default": True,
    "is_active": True,
    "contract_version": 3,
    "created_by_id": None,
    "updated_by_id": None,
}
_LEGACY_RECOGNITION = {
    "matcher_version": "context-profile-baseline-matcher.v2",
    "population": "legacy-v1-metadata-expanded-rev3.v1",
}
# Captured from the original 3ef657c4 service before the upgrade, with fixed
# org/profile UUIDs and literal full content. Never compute expectations anew.
_V1_GOLDENS = [
    (1, "5578fceed0b46d4b00b9f74924cdccd3ed05ea56f3595c6362850bf1468efea0", "311ea1ac2d624152ea146a57d74d3dc03de886eea632dc82a9cadcbfbabdf342"),
    (2, "387f120a016ccb3e9193c346cf8867ebd05f472e115285d89472e46fa90a6303", "04b195b9ce2db7f9c665e31b32237a9cefcf88d1695b1a6b5b213275d2ad3008"),
    (3, "1353133762aa5c9a75824848c607242a15011d92a1d7c247c14c2858aca4b448", "012c819be67f3f7f1c94c787b078575dbd548b882df9fa38ed0bca2519c8d34b"),
]


def _historical_values(organization, *, legacy=False, revision=3):
    values = deepcopy(_HISTORICAL_CONTENT)
    values.update(organization=organization, contract_version=revision)
    if not legacy:
        values["metadata"]["provisioning_contract"] = "context-profile-default.v3"
        values["metadata"]["surface_binding_rule"] = (
            "A surface qualifies iff every caller on it that validates the "
            "launch contract populates context['organization_knowledge'] "
            "before model I/O."
        )
    return values


def _historical_pair(*, legacy=False, revision=3):
    from users.models import Organization

    org = Organization(id=UUID("10000000-0000-0000-0000-000000000001"), name="Golden", slug="golden")
    predecessor = ContextProfile(
        id=UUID("20000000-0000-0000-0000-000000000001"),
        **_historical_values(org, legacy=legacy, revision=revision),
    )
    values = _historical_values(org, revision=1)
    values["slug"] = "organization-default-authoring"
    values["metadata"]["provisioning_contract"] = "context-profile-default.v4"
    values["launch_requirements"]["schema_version"] = "context-profile-launch.v3"
    values["launch_requirements"]["authoring_required_context_source_keys"] = []
    successor = ContextProfile(id=UUID("30000000-0000-0000-0000-000000000001"), **values)
    return org, predecessor, successor


@pytest.mark.parametrize("revision,plan_hash,content_hash", _V1_GOLDENS)
def test_source_pre_upgrade_v1_literal_hashes_and_replay(revision, plan_hash, content_hash):
    from context_profiles.baseline_rollout import _plan, _replay

    org, predecessor, successor = _historical_pair(revision=revision)
    plan = _plan(org, [predecessor])
    assert plan.plan_sha256 == plan_hash
    assert plan.predecessor.contract_sha256 == content_hash
    assert plan.schema_version == "context_profile_baseline_rollout.v1"
    assert "recognition" not in plan.model_dump()
    # Old persisted provenance is literal, not produced by the upgraded writer.
    successor.metadata["baseline_activation"] = {
        "matcher_version": "context-profile-baseline-matcher.v1",
        "plan_sha256": plan_hash,
        "predecessor_id": "20000000-0000-0000-0000-000000000001",
        "predecessor_revision": revision,
        "predecessor_contract_sha256": content_hash,
    }
    predecessor.is_default = False
    receipt = _replay(org, [predecessor, successor], plan_hash)
    assert receipt.status == "already_active"
    assert receipt.schema_version == "context_profile_baseline_rollout.v1"
    assert "recognition" not in receipt.model_dump()
    assert not receipt.writes_performed


@pytest.mark.acceptance
def test_source_exact_legacy_population_and_cross_org_hash():
    from context_profiles.baseline_rollout import _content, _plan, _untouched
    from users.models import Organization

    org, predecessor, _ = _historical_pair(legacy=True)
    assert _content(predecessor) == _HISTORICAL_CONTENT
    assert not _untouched(predecessor, org)  # The canonical predicate stays strict.
    first, second = _plan(org, [predecessor]), _plan(org, [predecessor])
    assert first.status == "planned"
    assert first.schema_version == "context_profile_baseline_rollout.v2"
    assert first.recognition.model_dump() == _LEGACY_RECOGNITION
    assert first.plan_sha256 == second.plan_sha256
    # Independent expected payload proves both discriminators are in the hash,
    # rather than only in the receipt. Target content is the literal fixture.
    target_values = _historical_values(org, revision=1)
    del target_values["organization"]
    target_values["slug"] = "organization-default-authoring"
    target_values["metadata"]["provisioning_contract"] = "context-profile-default.v4"
    target_values["launch_requirements"]["schema_version"] = "context-profile-launch.v3"
    target_values["launch_requirements"]["authoring_required_context_source_keys"] = []
    payload = {
        **_LEGACY_RECOGNITION, "organization_id": str(org.pk),
        "profiles": [{"id": str(predecessor.pk), "content": deepcopy(_HISTORICAL_CONTENT)}],
        "successor_slot_absent": True, "target": target_values,
    }

    def independent_hash(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()).hexdigest()
    assert first.plan_sha256 == independent_hash(payload)
    for discriminator in ("matcher_version", "population"):
        changed = {**payload, discriminator: "changed"}
        assert independent_hash(changed) != first.plan_sha256
    other = Organization(id=UUID("10000000-0000-0000-0000-000000000002"), name="Other", slug="other")
    assert _plan(other, [predecessor]).status == "refused"
    clone = ContextProfile(id=predecessor.pk, **_historical_values(other, legacy=True))
    other_plan = _plan(other, [clone])
    assert other_plan.status == "planned"
    assert other_plan.plan_sha256 != first.plan_sha256


@pytest.mark.parametrize("field,value", [
    ("name", "Custom"), ("slug", "custom"), ("description", "Edited"),
    ("profile_type", "motion"), ("instructions", "Edited"),
    ("constraints", {"custom": 1}), ("source_overrides", {"custom": True}),
    ("applies_to_engines", ["outbound_engine"]), ("applies_to_surfaces", []),
    ("applies_to_surfaces", ["sequence_builder", "content_generation", "aria_platform"]),
    ("applies_to_surfaces", list(reversed(_HISTORICAL_CONTENT["applies_to_surfaces"]))),
    ("applies_to_surfaces", [*_HISTORICAL_CONTENT["applies_to_surfaces"], "extra"]),
    ("applies_to_surfaces", tuple(_HISTORICAL_CONTENT["applies_to_surfaces"])),
    ("dimension_filters", {"include": {}, "exclude": {}, "inherit_unscoped": 1}),
    ("source_rules", {"eligible": [], "required": [], "suppressed": ["custom"], "weights": {}}),
    ("conflict_policy", {"on_unresolved": "deny", "precedence": []}),
    ("metadata", {}), ("metadata", {**_HISTORICAL_CONTENT["metadata"], "extra": 1}),
    ("metadata", {**_HISTORICAL_CONTENT["metadata"], "provisioning_contract": "context-profile-default.v2"}),
    ("is_active", False), ("is_active", 1), ("is_default", False), ("is_default", 1),
    ("contract_version", 1), ("contract_version", 2), ("contract_version", 4),
    ("contract_version", 3.0), ("contract_version", "3"), ("contract_version", True),
    ("created_by_id", UUID("40000000-0000-0000-0000-000000000001")),
    ("updated_by_id", UUID("40000000-0000-0000-0000-000000000001")),
])
def test_source_legacy_near_matches_refuse(field, value):
    from context_profiles.baseline_rollout import _plan

    org, predecessor, _ = _historical_pair(legacy=True)
    setattr(predecessor, field, deepcopy(value))
    receipt = _plan(org, [predecessor])
    assert receipt.status == "refused"
    assert receipt.schema_version == "context_profile_baseline_rollout.v1"
    assert "recognition" not in receipt.model_dump()
    assert not receipt.writes_performed


@pytest.mark.parametrize("key", list(_HISTORICAL_CONTENT["metadata"]))
@pytest.mark.parametrize("change", ["missing", "edited"])
def test_source_entire_legacy_metadata_is_required(key, change):
    from context_profiles.baseline_rollout import _plan

    org, predecessor, _ = _historical_pair(legacy=True)
    if change == "missing":
        del predecessor.metadata[key]
    else:
        predecessor.metadata[key] += " edited"
    assert _plan(org, [predecessor]).reason_code == "custom_default"


@pytest.mark.parametrize("path,value", [
    (("knowledge_context", "evidence_policy", "accepted_only"), 1),
    (("knowledge_context", "evidence_policy", "include_predictions"), 0),
    (("knowledge_context", "budgets", "max_cost_usd"), 1),
    (("knowledge_context", "budgets", "max_cost_usd"), float("nan")),
    (("knowledge_context", "budgets", "max_cost_usd"), float("inf")),
    (("knowledge_context", "budgets", "max_objects"), 100.0),
    (("knowledge_context", "budgets", "max_depth"), 4),
    (("required_context_source_keys",), []),
    (("schema_version",), "context-profile-launch.v3"),
])
def test_source_legacy_nested_policy_types_and_content_are_exact(path, value):
    from context_profiles.baseline_rollout import _plan

    org, predecessor, _ = _historical_pair(legacy=True)
    nested = predecessor.launch_requirements
    for key in path[:-1]:
        nested = nested[key]
    nested[path[-1]] = value
    assert _plan(org, [predecessor]).reason_code == "custom_default"


@pytest.mark.parametrize("legacy", [False, True])
def test_source_full_inventory_and_target_bind_hash(legacy, monkeypatch):
    import context_profiles.baseline_rollout as rollout

    org, predecessor, _ = _historical_pair(legacy=legacy)
    other = ContextProfile(id=UUID("20000000-0000-0000-0000-000000000002"), **_historical_values(org))
    other.is_default = other.is_active = False
    first = rollout._plan(org, [predecessor, other])
    other.instructions = "Inactive row changed"
    assert rollout._plan(org, [predecessor, other]).plan_sha256 != first.plan_sha256
    assert rollout._plan(org, [predecessor]).plan_sha256 != first.plan_sha256
    original = rollout.authoring_provisioned_field_values

    def changed_target(organization):
        values = original(organization)
        values["instructions"] = "Target changed"
        return values
    monkeypatch.setattr(rollout, "authoring_provisioned_field_values", changed_target)
    assert rollout._plan(org, [predecessor, other]).plan_sha256 != first.plan_sha256


@pytest.mark.parametrize("legacy,mutation", [
    (legacy, mutation)
    for legacy in (False, True)
    for mutation in ("matcher", "crossed", "missing", "extra", "revision_type", "predecessor", "successor", "other_org", "hash", "default")
    if legacy or mutation != "other_org"
])
def test_source_replay_dispatch_and_provenance_refuse(legacy, mutation):
    from context_profiles.baseline_rollout import _content, _digest, _plan, _replay
    from users.models import Organization

    org, predecessor, successor = _historical_pair(legacy=legacy)
    plan = _plan(org, [predecessor])
    provenance = {
        "matcher_version": "context-profile-baseline-matcher.v2" if legacy else "context-profile-baseline-matcher.v1",
        "plan_sha256": plan.plan_sha256,
        "predecessor_id": str(predecessor.pk),
        "predecessor_revision": predecessor.contract_version,
        "predecessor_contract_sha256": _digest(_content(predecessor)),
    }
    if legacy:
        provenance["population"] = _LEGACY_RECOGNITION["population"]
    successor.metadata["baseline_activation"] = provenance
    predecessor.is_default = False
    assert _replay(org, [predecessor, successor], plan.plan_sha256).status == "already_active"
    if mutation == "matcher":
        provenance["matcher_version"] = "context-profile-baseline-matcher.v99"
    elif mutation == "crossed":
        provenance["matcher_version"] = "context-profile-baseline-matcher.v1" if legacy else "context-profile-baseline-matcher.v2"
    elif mutation == "missing":
        del provenance["predecessor_id"]
    elif mutation == "extra":
        provenance["extra"] = "unexpected"
    elif mutation == "revision_type":
        provenance["predecessor_revision"] = "3"
    elif mutation == "predecessor":
        predecessor.instructions = "Drift"
    elif mutation == "successor":
        successor.metadata["extra"] = True
    elif mutation == "other_org":
        org = Organization(id=UUID("10000000-0000-0000-0000-000000000002"), name="Other", slug="other")
    elif mutation == "hash":
        provenance["plan_sha256"] = "a" * 64
    else:
        predecessor.is_default = True
    receipt = _replay(org, [predecessor, successor], plan.plan_sha256)
    assert receipt.status == "refused" and not receipt.writes_performed
    assert receipt.schema_version == "context_profile_baseline_rollout.v1"


@pytest.mark.parametrize("legacy", [False, True])
def test_source_replay_retains_post_activation_inventory_perimeter(legacy):
    from context_profiles.baseline_rollout import _content, _digest, _plan, _replay

    org, predecessor, successor = _historical_pair(legacy=legacy)
    plan = _plan(org, [predecessor])
    provenance = {
        "matcher_version": "context-profile-baseline-matcher.v2" if legacy else "context-profile-baseline-matcher.v1",
        "plan_sha256": plan.plan_sha256,
        "predecessor_id": str(predecessor.pk), "predecessor_revision": 3,
        "predecessor_contract_sha256": _digest(_content(predecessor)),
    }
    if legacy:
        provenance["population"] = _LEGACY_RECOGNITION["population"]
    successor.metadata["baseline_activation"] = provenance
    predecessor.is_default = False
    other = ContextProfile(**_historical_values(org))
    other.slug = "unrelated"
    other.is_default = False
    other.instructions = "Changed after activation"
    replay = _replay(org, [predecessor, other, successor], plan.plan_sha256)
    assert replay.status == "already_active"
    assert not replay.writes_performed


@pytest.mark.django_db
@pytest.mark.acceptance
def test_outstanding_literal_v1_plan_applies_after_upgrade(settings):
    from users.models import Organization

    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    org, predecessor, _ = _historical_pair(revision=3)
    Organization.objects.bulk_create([org])
    ContextProfile.all_objects.bulk_create([predecessor])
    receipt = apply_platform_baseline_activation(organization=org, expected_plan_sha256=_V1_GOLDENS[2][1])
    assert receipt.status == "applied"
    assert receipt.schema_version == "context_profile_baseline_rollout.v1"
    assert "recognition" not in receipt.model_dump()


@pytest.mark.django_db
@pytest.mark.acceptance
@pytest.mark.parametrize("mutation", ["edit_inactive", "insert_inactive", "collision", "second_default"])
def test_legacy_full_inventory_drift_refuses_without_writes(organization, settings, mutation):
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    _baseline(organization, 3, "legacy")
    other = ContextProfile.all_objects.create(organization=organization, name="Other", slug="other", is_active=False)
    plan = plan_platform_baseline_activation(organization=organization)
    if mutation == "edit_inactive":
        ContextProfile.all_objects.filter(pk=other.pk).update(instructions="Drift")
    elif mutation == "second_default":
        ContextProfile.all_objects.filter(pk=other.pk).update(is_default=True)
    else:
        ContextProfile.all_objects.create(
            organization=organization, name="New", is_active=False,
            slug="organization-default-authoring" if mutation == "collision" else "new",
        )
    before = _rows(organization)
    receipt = apply_platform_baseline_activation(organization=organization, expected_plan_sha256=plan.plan_sha256)
    assert receipt.status == "refused" and not receipt.writes_performed
    assert receipt.schema_version == "context_profile_baseline_rollout.v1"
    assert _rows(organization) == before


@pytest.mark.parametrize("revision,plan_hash,content_hash", _V1_GOLDENS)
def test_source_v1_plan_wire_is_literal_pre_upgrade_shape(revision, plan_hash, content_hash):
    from context_profiles.baseline_rollout import _plan

    org, predecessor, _ = _historical_pair(revision=revision)
    expected = {
        "schema_version": "context_profile_baseline_rollout.v1",
        "command": "create_context_profile",
        "operation": "activate-platform-baseline",
        "mode": "plan",
        "organization_id": "10000000-0000-0000-0000-000000000001",
        "organization_slug": "golden",
        "status": "planned",
        "reason_code": None,
        "plan_sha256": plan_hash,
        "expected_plan_sha256": None,
        "predecessor": {
            "id": "20000000-0000-0000-0000-000000000001", "slug": "organization-default",
            "contract_revision": revision, "launch_schema_version": "context-profile-launch.v2",
            "contract_sha256": content_hash, "is_default": True, "is_active": True,
        },
        "successor": None,
        "planned_successor_slug": "organization-default-authoring",
        "target_launch_schema_version": "context-profile-launch.v3",
        "gate_enabled": False,
        "writes_performed": False,
        "changes": {"profiles_created": 0, "defaults_demoted": 0, "existing_contract_revisions_changed": 0},
        "deployment_proof": "external_precondition_not_verified_by_command",
    }
    assert _plan(org, [predecessor]).model_dump_json() == json.dumps(expected, separators=(",", ":"))


@pytest.mark.parametrize("recognition", [
    None, {}, [], "legacy-v1-metadata-expanded-rev3.v1",
    {"matcher_version": "context-profile-baseline-matcher.v2"},
    {"population": "legacy-v1-metadata-expanded-rev3.v1"},
    {**_LEGACY_RECOGNITION, "extra": True},
    {**_LEGACY_RECOGNITION, "matcher_version": "context-profile-baseline-matcher.v1"},
    {**_LEGACY_RECOGNITION, "population": "canonical-v3-metadata.v1"},
    {**_LEGACY_RECOGNITION, "matcher_version": 2},
])
def test_source_v2_receipt_recognition_is_required_and_closed(recognition):
    from pydantic import ValidationError
    from context_profiles.baseline_rollout import LegacyBaselineRolloutReceipt, _plan

    org, predecessor, _ = _historical_pair(legacy=True)
    payload = _plan(org, [predecessor]).model_dump()
    payload["recognition"] = recognition
    with pytest.raises(ValidationError):
        LegacyBaselineRolloutReceipt.model_validate(payload)


def test_source_receipt_versions_do_not_accept_crossed_shapes_or_v2_refusal():
    from pydantic import ValidationError
    from context_profiles.baseline_rollout import BaselineRolloutReceipt, LegacyBaselineRolloutReceipt, _plan

    org, predecessor, _ = _historical_pair(legacy=True)
    payload = _plan(org, [predecessor]).model_dump()
    assert LegacyBaselineRolloutReceipt.model_validate(payload).model_dump() == payload
    recognition = LegacyBaselineRolloutReceipt.model_validate(payload).recognition
    with pytest.raises(ValidationError):
        recognition.population = "legacy-v1-metadata-expanded-rev3.v99"
    with pytest.raises(ValidationError):
        BaselineRolloutReceipt.model_validate(payload)
    with pytest.raises(ValidationError):
        BaselineRolloutReceipt.model_validate({**payload, "schema_version": "context_profile_baseline_rollout.v1"})
    for change in [{"recognition": None}, {"status": "refused"}, {"reason_code": "custom_default"}, {"schema_version": "context_profile_baseline_rollout.v99"}, {"extra": 1}]:
        with pytest.raises(ValidationError):
            LegacyBaselineRolloutReceipt.model_validate({**payload, **change})
    del payload["recognition"]
    with pytest.raises(ValidationError):
        LegacyBaselineRolloutReceipt.model_validate(payload)


@pytest.mark.parametrize("mutation", ["missing_population", "extra_population", "wrong_population", "float_revision", "bool_revision", "null_provenance", "wrong_successor_org", "integer_boolean", "nonfinite_predecessor"])
def test_source_v2_replay_rejects_malformed_provenance(mutation):
    from context_profiles.baseline_rollout import _content, _digest, _plan, _replay

    org, predecessor, successor = _historical_pair(legacy=True)
    plan = _plan(org, [predecessor])
    provenance = {
        **_LEGACY_RECOGNITION, "plan_sha256": plan.plan_sha256,
        "predecessor_id": str(predecessor.pk), "predecessor_revision": 3,
        "predecessor_contract_sha256": _digest(_content(predecessor)),
    }
    successor.metadata["baseline_activation"] = provenance
    predecessor.is_default = False
    if mutation == "missing_population":
        del provenance["population"]
    elif mutation == "extra_population":
        provenance["extra"] = "extra"
    elif mutation == "wrong_population":
        provenance["population"] = "legacy-v1-metadata-expanded-rev3.v99"
    elif mutation == "float_revision":
        provenance["predecessor_revision"] = 3.0
    elif mutation == "bool_revision":
        provenance["predecessor_revision"] = True
    elif mutation == "null_provenance":
        successor.metadata["baseline_activation"] = None
    elif mutation == "wrong_successor_org":
        successor.organization_id = UUID("10000000-0000-0000-0000-000000000002")
    elif mutation == "nonfinite_predecessor":
        predecessor.launch_requirements["knowledge_context"]["budgets"]["max_cost_usd"] = float("nan")
    else:
        successor.is_active = 1
    before = deepcopy((_content(predecessor), _content(successor)))
    receipt = _replay(org, [predecessor, successor], plan.plan_sha256)
    assert receipt.status == "refused" and not receipt.writes_performed
    assert json.dumps(before, sort_keys=True) == json.dumps(
        (_content(predecessor), _content(successor)), sort_keys=True
    )


@pytest.mark.django_db
def test_legacy_actual_apply_replay_provenance_and_cross_org_refuse(organization, organization_two, settings):
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    _baseline(organization, 3, "legacy")
    plan = plan_platform_baseline_activation(organization=organization)
    applied = apply_platform_baseline_activation(organization=organization, expected_plan_sha256=plan.plan_sha256)
    successor = ContextProfile.all_objects.get(pk=applied.successor.id)
    provenance = deepcopy(successor.metadata["baseline_activation"])
    del provenance["population"]
    metadata = {**successor.metadata, "baseline_activation": provenance}
    ContextProfile.all_objects.filter(pk=successor.pk).update(metadata=metadata)
    before = _rows(organization)
    refused = apply_platform_baseline_activation(organization=organization, expected_plan_sha256=plan.plan_sha256)
    assert refused.reason_code == "baseline_changed" and not refused.writes_performed
    assert _rows(organization) == before
    other_before = _rows(organization_two)
    other_receipt = apply_platform_baseline_activation(organization=organization_two, expected_plan_sha256=plan.plan_sha256)
    assert other_receipt.status == "refused" and not other_receipt.writes_performed
    assert _rows(organization_two) == other_before
