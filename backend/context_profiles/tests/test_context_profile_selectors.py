from __future__ import annotations

import pytest

from context_profiles.models import ContextProfile, default_launch_requirements
from context_profiles.selectors import ContextProfileSelectionError, require_context_profile


def _profile(organization, **overrides):
    sequence = ContextProfile.all_objects.filter(organization=organization).count() + 1
    values = {
        "organization": organization,
        "name": f"Profile {sequence}",
        "slug": f"profile-{sequence}",
        "is_default": True,
        "is_active": True,
        "applies_to_engines": ["outbound_engine"],
        "applies_to_surfaces": ["sequence_builder"],
        "launch_requirements": default_launch_requirements(),
    }
    values.update(overrides)
    return ContextProfile.all_objects.create(**values)


@pytest.mark.django_db
def test_require_context_profile_returns_one_eligible_default(organization):
    expected = _profile(organization)
    _profile(
        organization,
        slug="research-only",
        is_default=False,
        applies_to_engines=["research_engine"],
    )

    selected = require_context_profile(
        organization=organization,
        engine_key="outbound_engine",
        surface_key="sequence_builder",
    )

    assert selected == expected


@pytest.mark.django_db
def test_require_context_profile_fails_closed_when_missing_or_ambiguous(organization):
    with pytest.raises(ContextProfileSelectionError) as missing:
        require_context_profile(
            organization=organization,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
        )
    assert missing.value.reason_code == "context_profile_missing"

    first = _profile(organization)
    second = _profile(organization, slug="second-default")
    ContextProfile.all_objects.filter(id__in=[first.id, second.id]).update(is_default=True)

    with pytest.raises(ContextProfileSelectionError) as ambiguous:
        require_context_profile(
            organization=organization,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
        )
    assert ambiguous.value.reason_code == "context_profile_ambiguous"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("overrides", "reason_code"),
    [
        ({"is_active": False}, "context_profile_inactive"),
        ({"applies_to_engines": ["research_engine"]}, "context_profile_engine_mismatch"),
        ({"applies_to_surfaces": ["research_chat"]}, "context_profile_surface_mismatch"),
        (
            {"launch_requirements": {"schema_version": "client-special.v1"}},
            "context_profile_unreadable",
        ),
    ],
)
def test_requested_context_profile_fails_with_typed_reason(organization, overrides, reason_code):
    profile = _profile(organization, **overrides)

    with pytest.raises(ContextProfileSelectionError) as exc_info:
        require_context_profile(
            organization=organization,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
            requested=str(profile.id),
        )

    assert exc_info.value.reason_code == reason_code


@pytest.mark.django_db
def test_requested_foreign_profile_is_indistinguishable_from_missing(
    organization, organization_two
):
    foreign = _profile(organization_two)

    with pytest.raises(ContextProfileSelectionError) as exc_info:
        require_context_profile(
            organization=organization,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
            requested=str(foreign.id),
        )

    assert exc_info.value.reason_code == "context_profile_missing"
    assert str(foreign.id) not in str(exc_info.value)


@pytest.mark.django_db
def test_legacy_launch_contract_is_unreadable(organization):
    profile = _profile(
        organization,
        launch_requirements={
            "schema_version": "context-profile-launch.v1",
            "required_context_source_keys": [],
            "required_knowledge_base_ids": [],
        },
    )

    with pytest.raises(ContextProfileSelectionError) as exc_info:
        require_context_profile(
            organization=organization,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
            requested=profile.slug,
        )

    assert exc_info.value.reason_code == "context_profile_unreadable"


@pytest.mark.django_db
def test_selected_document_policy_does_not_change_real_operational_defaults(organization):
    from context_profiles.selectors import resolved_knowledge_context_binding

    profile = _profile(organization)
    selected = require_context_profile(
        organization=organization, engine_key="outbound_engine", surface_key="sequence_builder"
    )
    binding = resolved_knowledge_context_binding(selected)
    assert binding["operation"] == "prepare_context"
    assert binding["evidence_policy"] == {"accepted_only": True, "include_predictions": False}
    assert binding["selection_lens"]["dimensions"]["inherit_unscoped"] is True
    assert binding["selection_lens"]["sources"] == {
        "eligible": [],
        "required": [],
        "suppressed": [],
        "weights": {},
    }
    launch = default_launch_requirements()
    launch["knowledge_context"]["selected_document_allowed"] = True
    profile.launch_requirements = launch
    profile.save()
    with pytest.raises(ContextProfileSelectionError):
        resolved_knowledge_context_binding(profile)


def _authoring_case():
    from uuid import uuid4
    from context_profiles.launch_contracts import (
        AuthoringLaunchAdmission,
        CurrentAuthoringAuthority,
        LaunchRuntimeIdentity,
        NormalizedProfileBinding,
    )

    profile = ContextProfile(organization_id=uuid4(), name="Pure", slug="pure")
    identity = LaunchRuntimeIdentity(
        organization_id=profile.organization_id,
        actor_id=7,
        session_id=uuid4(),
        run_record_id=uuid4(),
        run_key="run-key",
        execution_id=uuid4(),
        profile_id=profile.pk,
        profile_revision=1,
        engine_key="outbound_engine",
        surface_key="sequence_builder",
    )
    binding = NormalizedProfileBinding(profile.pk, 1, {}, "a" * 64)
    operations = frozenset({"publish_collaborative_brief", "read_brief_source"})

    class CurrentValidator:
        calls = 0
        authority = CurrentAuthoringAuthority(
            identity, "coauthoring", operations, operations, binding
        )

        def current_authority(self):
            self.calls += 1
            return self.authority

    validator = CurrentValidator()
    admission = AuthoringLaunchAdmission._from_validator(validator)
    return profile, validator, admission


def test_launch_policy_preserves_v2_normalization_and_operational_without_identity():
    from context_profiles.launch_contracts import parse_launch_contract
    from context_profiles.selectors import resolve_launch_requirements

    raw = default_launch_requirements()
    raw["required_context_source_keys"] = [" custom ", "organization_knowledge", "custom"]
    expected = {**raw, "required_context_source_keys": ["custom", "organization_knowledge"]}
    assert parse_launch_contract(raw).model_dump() == expected
    profile = ContextProfile(launch_requirements=raw)
    assert resolve_launch_requirements(profile).required_context_source_keys == (
        "custom",
        "organization_knowledge",
    )
    assert resolve_launch_requirements(profile).purpose == "operational"


@pytest.mark.parametrize(
    "mutation",
    [
        {"schema_version": "context-profile-launch.v1"},
        {"required_context_source_keys": [" "]},
        {"required_context_source_keys": None},
        {"unknown": True},
    ],
)
def test_launch_policy_keeps_legacy_refusals(mutation):
    from context_profiles.launch_contracts import parse_launch_contract

    with pytest.raises(ContextProfileSelectionError, match="context_profile_unreadable"):
        parse_launch_contract({**default_launch_requirements(), **mutation})


def test_launch_policy_authoring_pair_and_current_operation(settings):
    from dataclasses import replace
    from context_profiles.selectors import resolve_launch_requirements, require_authoring_operation

    settings.COLLABORATIVE_AUTHORING_ENABLED = True
    profile, validator, admission = _authoring_case()
    kwargs = dict(
        engine_key="outbound_engine",
        surface_key="sequence_builder",
        authoring_binding=admission.binding,
        authoring_validator=validator,
    )
    # v2 remains strict even with valid authoring authority.
    assert resolve_launch_requirements(profile, **kwargs).required_context_source_keys == (
        "organization_knowledge",
    )
    profile.launch_requirements = {
        **default_launch_requirements(),
        "schema_version": "context-profile-launch.v3",
        "authoring_required_context_source_keys": [],
    }
    assert resolve_launch_requirements(profile, **kwargs).required_context_source_keys == ()
    assert resolve_launch_requirements(profile).required_context_source_keys == (
        "organization_knowledge",
    )
    require_authoring_operation(profile=profile, **kwargs, operation_name="read_brief_source")
    validator.authority = replace(
        validator.authority, admitted_operations=frozenset({"publish_collaborative_brief"})
    )
    with pytest.raises(ContextProfileSelectionError, match="operation_denied"):
        require_authoring_operation(profile=profile, **kwargs, operation_name="read_brief_source")
    assert validator.calls == 5
    for missing in ("authoring_binding", "authoring_validator"):
        invalid = {**kwargs, missing: None}
        with pytest.raises(ContextProfileSelectionError):
            resolve_launch_requirements(profile, **invalid)


@pytest.mark.parametrize(
    "field",
    [
        "organization_id",
        "actor_id",
        "session_id",
        "run_record_id",
        "run_key",
        "execution_id",
        "profile_id",
        "profile_revision",
        "engine_key",
        "surface_key",
    ],
)
def test_launch_policy_rejects_changed_current_identity(settings, field):
    from dataclasses import replace
    from uuid import UUID, uuid4
    from context_profiles.selectors import resolve_launch_requirements

    settings.COLLABORATIVE_AUTHORING_ENABLED = True
    profile, validator, admission = _authoring_case()
    previous = getattr(validator.authority.identity, field)
    changed = (
        uuid4()
        if isinstance(previous, UUID)
        else previous + 1 if isinstance(previous, int) else previous + "-changed"
    )
    validator.authority = replace(
        validator.authority, identity=replace(validator.authority.identity, **{field: changed})
    )
    with pytest.raises(ContextProfileSelectionError):
        resolve_launch_requirements(
            profile,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
            authoring_binding=admission.binding,
            authoring_validator=validator,
        )


@pytest.mark.parametrize(
    "operations", [frozenset(), frozenset({"read_file"}), frozenset({"send_email"})]
)
def test_launch_policy_rejects_unknown_or_empty_operations(settings, operations):
    from dataclasses import replace
    from context_profiles.selectors import resolve_launch_requirements

    settings.COLLABORATIVE_AUTHORING_ENABLED = True
    profile, validator, admission = _authoring_case()
    validator.authority = replace(validator.authority, admitted_operations=operations)
    with pytest.raises(ContextProfileSelectionError):
        resolve_launch_requirements(
            profile,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
            authoring_binding=admission.binding,
            authoring_validator=validator,
        )


def test_launch_policy_binding_copies_overlay_and_gate_is_independent(settings):
    from dataclasses import FrozenInstanceError
    from uuid import uuid4
    from context_profiles.launch_contracts import NormalizedProfileBinding, parse_launch_contract
    from context_profiles.selectors import resolve_launch_requirements

    overlay = {"title": "Original"}
    binding = NormalizedProfileBinding(uuid4(), 1, overlay, "a" * 64)
    overlay["title"] = "Changed"
    assert binding.campaign_context["title"] == "Original"
    with pytest.raises(TypeError):
        binding.campaign_context["title"] = "Changed"
    with pytest.raises(FrozenInstanceError):
        binding.context_profile_revision = 2
    profile, validator, admission = _authoring_case()
    profile.launch_requirements = {
        **default_launch_requirements(),
        "schema_version": "context-profile-launch.v3",
        "authoring_required_context_source_keys": [],
    }
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    assert parse_launch_contract(profile.launch_requirements).schema_version.endswith("v3")
    assert resolve_launch_requirements(profile).purpose == "operational"
    with pytest.raises(ContextProfileSelectionError, match="authoring_disabled"):
        resolve_launch_requirements(
            profile,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
            authoring_binding=admission.binding,
            authoring_validator=validator,
        )


@pytest.mark.parametrize(
    "stored,effective,enabled,refused",
    [
        (None, "context-profile-launch.v2", False, False),
        (None, "context-profile-launch.v3", False, True),
        ("context-profile-launch.v2", "context-profile-launch.v2", False, False),
        ("context-profile-launch.v2", "context-profile-launch.v3", False, True),
        ("context-profile-launch.v3", "context-profile-launch.v3", False, True),
        ("context-profile-launch.v3", "context-profile-launch.v2", False, True),
        ("context-profile-launch.v3", "context-profile-launch.v3", True, False),
        ("context-profile-launch.v3", "context-profile-launch.v2", True, False),
    ],
)
def test_write_admission_stored_effective_matrix(stored, effective, enabled, refused):
    from context_profiles.launch_contracts import (
        ContextProfileWriteAdmissionError,
        require_profile_write_admission,
    )

    kwargs = dict(
        stored_schema_version=stored, effective_schema_version=effective, authoring_enabled=enabled
    )
    if refused:
        with pytest.raises(
            ContextProfileWriteAdmissionError, match="context_profile_v3_write_disabled"
        ):
            require_profile_write_admission(**kwargs)
    else:
        require_profile_write_admission(**kwargs)


@pytest.mark.parametrize("invalid", ["true", "false", "", 0, 1, None])
def test_write_admission_rejects_non_boolean_setting(invalid):
    from context_profiles.launch_contracts import (
        ContextProfileWriteAdmissionError,
        require_profile_write_admission,
    )

    with pytest.raises(ContextProfileWriteAdmissionError, match="invalid_configuration"):
        require_profile_write_admission(
            stored_schema_version=None,
            effective_schema_version="context-profile-launch.v2",
            authoring_enabled=invalid,
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("authoring_required_context_source_keys", None),
        ("authoring_required_context_source_keys", [" "]),
        ("required_context_source_keys", None),
    ],
)
def test_write_admission_v3_serializer_uses_closed_parser(field, value):
    from context_profiles.serializers import ContextProfileSerializer
    from rest_framework.exceptions import ValidationError

    policy = {
        **default_launch_requirements(),
        "schema_version": "context-profile-launch.v3",
        "authoring_required_context_source_keys": [],
    }
    policy[field] = value
    with pytest.raises(ValidationError, match="closed v3 schema"):
        ContextProfileSerializer().validate_launch_requirements(policy)


def test_write_admission_v2_serializer_keeps_legacy_adapter_errors_and_normalization():
    from context_profiles.serializers import ContextProfileSerializer
    from rest_framework.exceptions import ValidationError

    serializer = ContextProfileSerializer()
    policy = default_launch_requirements()
    policy["required_context_source_keys"] = [" x ", "", "x"]
    assert serializer.validate_launch_requirements(policy)["required_context_source_keys"] == ["x"]
    del policy["required_context_source_keys"]
    assert serializer.validate_launch_requirements(policy)["required_context_source_keys"] == []
    for invalid, message in [
        (None, "Launch requirements must be an object."),
        ({"schema_version": "v1"}, "schema_version must be context-profile-launch.v2."),
        ({**policy, "x": 1}, "Unknown launch requirement keys: x."),
    ]:
        with pytest.raises(ValidationError, match=message):
            serializer.validate_launch_requirements(invalid)


def test_explicit_request_without_an_organization_is_missing_not_a_bind_error():
    from context_profiles.selectors import resolve_explicit_context_profile_request

    with pytest.raises(ContextProfileSelectionError) as exc_info:
        resolve_explicit_context_profile_request(
            organization=None,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
            user_text="Use the default profile",
        )

    assert exc_info.value.reason_code == "context_profile_missing"


COMPANY_BRAIN_ASKS = [
    # W1 B-S3, word for word: it ended the Builder run in RUN_ERROR.
    "Use what our Company Brain says about our product and customers in the first email.",
    "Use the Company Brain for the offer.",
    "Work from our company brain on this one.",
    "Use our Company Brain facts in step one, then use the Company Brain again for step two.",
]


@pytest.mark.parametrize("text", COMPANY_BRAIN_ASKS)
def test_an_ask_about_the_company_brain_is_not_a_profile_directive(text):
    """ "Company Brain" names the published knowledge, never a profile (ADR 0008).

    No organization is given: before the fix each ask read as a directive and
    failed ``context_profile_missing`` here, without any profile lookup.
    """
    from context_profiles.selectors import (
        explicit_context_profile_label,
        resolve_explicit_context_profile_request,
    )

    assert (
        resolve_explicit_context_profile_request(
            organization=None,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
            user_text=text,
        )
        == ""
    )
    assert explicit_context_profile_label(text) == ""


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("Use the Acme profile for this sequence", "Acme"),
        ("Use the Northwind Brain", "Northwind"),
        ("Switch me to the Sales Team profile", "Sales Team"),
    ],
)
def test_a_real_profile_directive_still_names_its_profile(text, label):
    from context_profiles.selectors import (
        explicit_context_profile_label,
        resolve_explicit_context_profile_request,
    )

    assert explicit_context_profile_label(text) == label
    # Still a directive: with no organization it fails closed, as before.
    with pytest.raises(ContextProfileSelectionError) as exc_info:
        resolve_explicit_context_profile_request(
            organization=None,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
            user_text=text,
        )
    assert exc_info.value.reason_code == "context_profile_missing"


def test_a_second_directive_is_still_ambiguous_but_the_company_brain_is_not_one():
    from context_profiles.selectors import resolve_explicit_context_profile_request

    def resolve(text):
        return resolve_explicit_context_profile_request(
            organization=None,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
            user_text=text,
        )

    with pytest.raises(ContextProfileSelectionError) as exc_info:
        resolve("Use the Sales profile, then switch to the Acme profile")
    assert exc_info.value.reason_code == "context_profile_ambiguous"

    # A later mention of the Company Brain does not make a real directive ambiguous.
    with pytest.raises(ContextProfileSelectionError) as exc_info:
        resolve("Use the Sales profile and use our Company Brain for the offer")
    assert exc_info.value.reason_code == "context_profile_missing"

    # The Company Brain first does not hide a real directive after it.
    with pytest.raises(ContextProfileSelectionError) as exc_info:
        resolve("Use the Company Brain, and switch to the Acme profile")
    assert exc_info.value.reason_code == "context_profile_ambiguous"


@pytest.mark.django_db
def test_the_profile_names_offered_are_this_organizations_usable_profiles_only(
    organization, organization_two
):
    """W1 D-6a: the in-chat answer for a missing profile lists only what this
    operator could select here: never another organization's profile, an
    inactive one, or one for another engine or surface."""

    from context_profiles.selectors import context_profile_names

    _profile(organization, name="Sales Team", slug="sales-team")
    _profile(organization, name="Owners", slug="owners", is_default=False)
    _profile(organization, name="Archived", slug="archived", is_default=False, is_active=False)
    _profile(
        organization,
        name="Research Only",
        slug="research-only",
        is_default=False,
        applies_to_engines=["research_engine"],
    )
    _profile(
        organization,
        name="Other Surface",
        slug="other-surface",
        is_default=False,
        applies_to_surfaces=["content_generation"],
    )
    _profile(organization_two, name="Foreign Org", slug="foreign-org")

    names = context_profile_names(
        organization=organization, engine_key="outbound_engine", surface_key="sequence_builder"
    )

    assert names == ["Owners", "Sales Team"]
