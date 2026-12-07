from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.contrib.auth.models import User
from django.db import close_old_connections, connection
from django.urls import reverse
from rest_framework import status

import pytest

from context_profiles.models import (
    ContextProfile,
    ContextProfileContractConflict,
    default_launch_requirements,
)
from users.models import Membership, UserProfile


def _items(response):
    """Rows from a list response, paginated or not.

    The destination project configures no default pagination, so a list comes
    back as a bare array; the source's project paginated it into ``results``.
    Both shapes are what the frontend client already tolerates, and the app's
    contract is the row shape rather than the envelope.
    """

    data = response.data
    return data["results"] if isinstance(data, dict) and "results" in data else data


def _unlinked_actor(
    organization,
    *,
    role,
    username,
    email,
    password="testpass123",
    first_name="",
    last_name="",
    is_staff=False,
):
    """Mint a FRESH actor whose role authority is an UNLINKED ``Membership`` row.

    The row carries the same role as the ``UserProfile`` mirror, the same
    organization and ``is_active=True``. The linked-only filter in
    ``users.access_roles`` cannot see an unlinked row, so the resolver falls
    back to the mirror today and the row becomes the authority when
    ``Membership`` takes over (contract
    ``importer_fixture_migration_measured_ab``). Every call mints a NEW
    user, so the one ``uniq_membership_org_user`` slot per
    (organization, user) pair is never a shared fixture's slot.

    ``username``/``email``/name kwargs reproduce the identity of the conftest
    fixture this module shadows, so assertions that name the fixture actor's
    identity stay valid verbatim.
    """
    actor = User.objects.create_user(
        username=username,
        email=email,
        password=password,
        first_name=first_name,
        last_name=last_name,
        is_staff=is_staff,
    )
    UserProfile.objects.create(user=actor, organization=organization, role=role)
    Membership.objects.create(
        organization=organization,
        user=actor,
        role=role,
        is_active=True,
    )
    return actor


@pytest.fixture
def authenticated_client(api_client, organization):
    """This module's clients drive a fresh unlinked-membership actor.

    The module-level override replaces the shared ``authenticated_client``
    fixture for every test in this file. The shared fixtures stay unlinked
    (the pin at ``backend/tests/test_tenancy_fixture_membership_linkage.py``
    forbids rows on them), so every gated call site here receives a fresh
    actor minted by ``_unlinked_actor`` instead, with the same identity
    (username, email, names) the conftest fixture would have built.
    """
    actor = _unlinked_actor(
        organization,
        role="user",
        username="testuser",
        email="test@example.com",
        first_name="Test",
        last_name="User",
    )
    api_client.force_login(actor)
    api_client.force_authenticate(user=actor)
    return api_client


@pytest.fixture
def admin_client(api_client, organization):
    """This module's admin clients drive a fresh unlinked-membership admin.

    Same override shape as ``authenticated_client`` above, for the admin
    leg. The fresh actor keeps the conftest ``admin_user`` fixture's
    identity — including its email, which
    ``test_admin_can_create_and_set_default_context_profile`` asserts as
    ``created_by`` — plus ``is_staff``, and gains the unlinked ``admin``
    row.
    """
    actor = _unlinked_actor(
        organization,
        role="admin",
        username="admin",
        email="admin@example.com",
        password="adminpass123",
        first_name="Admin",
        last_name="User",
        is_staff=True,
    )
    api_client.force_authenticate(user=actor)
    return api_client


@pytest.mark.django_db
def test_admin_can_create_and_set_default_context_profile(admin_client, organization):
    url = reverse("context_profiles:context-profile-list")

    response = admin_client.post(
        url,
        {
            "name": "Enterprise Field Service",
            "slug": "enterprise-field-service",
            "description": "Enterprise motion for field-service buyers.",
            "profile_type": "motion",
            "applies_to_surfaces": ["sequence_builder", "content_generation"],
            "applies_to_engines": ["outbound_engine", "outbound_engine"],
            "launch_requirements": default_launch_requirements(),
            "instructions": "Prioritize enterprise operational pain and multi-location language.",
            "constraints": {"avoid": ["consumer framing"]},
            "source_overrides": {
                "organization_knowledge": {"minimum_evidence_strength": "primary"}
            },
            "is_default": True,
            "is_active": True,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED
    payload = response.data
    assert str(payload["organization"]) == str(organization.id)
    assert payload["slug"] == "enterprise-field-service"
    assert payload["is_default"] is True
    assert payload["applies_to_engines"] == ["outbound_engine"]
    assert payload["launch_requirements"]["schema_version"] == "context-profile-launch.v2"
    assert payload["contract_version"] == 1

    profile = ContextProfile.all_objects.get(organization=organization)
    assert profile.instructions.startswith("Prioritize enterprise")
    assert profile.created_by.email == "admin@example.com"


@pytest.mark.django_db
def test_context_profile_launch_contract_rejects_unknown_keys(admin_client, organization):
    response = admin_client.post(
        reverse("context_profiles:context-profile-list"),
        {
            "name": "Invalid launch contract",
            "slug": "invalid-launch-contract",
            "applies_to_engines": ["outbound_engine"],
            "launch_requirements": {
                "schema_version": "context-profile-launch.v2",
                "required_context_source_keys": [],
                "knowledge_context": default_launch_requirements()["knowledge_context"],
                "client_rule": "acme-only",
            },
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "launch_requirements" in response.data


@pytest.mark.django_db
def test_context_profile_launch_contract_rejects_v1(admin_client):
    response = admin_client.post(
        reverse("context_profiles:context-profile-list"),
        {
            "name": "Legacy contract",
            "slug": "legacy-contract",
            "launch_requirements": {
                "schema_version": "context-profile-launch.v1",
                "required_context_source_keys": [],
                "required_knowledge_base_ids": [],
            },
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "launch_requirements" in response.data


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("applies_to_engines", {"client": "acme"}),
        ("applies_to_surfaces", ["sequence_builder", {"client": "northwind"}]),
        ("applies_to_engines", [f"engine-{index}" for index in range(101)]),
    ],
)
def test_context_profile_bindings_reject_untyped_or_unbounded_values(
    admin_client, field_name, value
):
    response = admin_client.post(
        reverse("context_profiles:context-profile-list"),
        {
            "name": "Invalid bindings",
            "slug": f"invalid-{field_name}-{len(str(value))}",
            field_name: value,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert field_name in response.data


@pytest.mark.django_db
def test_context_profile_launch_contract_rejects_legacy_id_field(admin_client):
    response = admin_client.post(
        reverse("context_profiles:context-profile-list"),
        {
            "name": "Legacy ID contract",
            "slug": "legacy-id-contract",
            "launch_requirements": {
                "schema_version": "context-profile-launch.v2",
                "required_context_source_keys": [],
                "required_knowledge_base_ids": ["not-a-uuid"],
                "knowledge_context": default_launch_requirements()["knowledge_context"],
            },
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "launch_requirements" in response.data


@pytest.mark.django_db
def test_context_profile_contract_version_increments_for_contract_changes(
    admin_client, organization
):
    profile = ContextProfile.all_objects.create(
        organization=organization,
        name="Versioned profile",
        slug="versioned-profile",
    )

    response = admin_client.patch(
        reverse("context_profiles:context-profile-detail", args=[profile.id]),
        {"applies_to_engines": ["outbound_engine"]},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data["contract_version"] == 2

    cosmetic_response = admin_client.patch(
        reverse("context_profiles:context-profile-detail", args=[profile.id]),
        {"name": "Renamed profile"},
        format="json",
    )

    assert cosmetic_response.status_code == status.HTTP_200_OK
    assert cosmetic_response.data["contract_version"] == 2


@pytest.mark.django_db(transaction=True)
def test_concurrent_context_contract_edits_publish_distinct_versions(organization):
    if not connection.features.has_select_for_update:
        pytest.skip("requires a database with row-level locking")

    profile = ContextProfile.all_objects.create(
        organization=organization,
        name="Concurrent profile",
        slug="concurrent-profile",
    )
    barrier = Barrier(2)

    def update_contract(field_name, value):
        close_old_connections()
        try:
            stale = ContextProfile.all_objects.get(pk=profile.pk)
            setattr(stale, field_name, value)
            barrier.wait(timeout=5)
            stale.save()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(update_contract, "instructions", "First concurrent edit"),
            executor.submit(update_contract, "constraints", {"tone": "direct"}),
        ]
        for future in futures:
            future.result(timeout=10)

    profile.refresh_from_db()
    assert profile.contract_version == 3
    assert profile.instructions == "First concurrent edit"
    assert profile.constraints == {"tone": "direct"}


@pytest.mark.django_db(transaction=True)
def test_stale_overlapping_context_contract_edit_is_rejected(organization):
    profile = ContextProfile.all_objects.create(
        organization=organization,
        name="Conflicting profile",
        slug="conflicting-profile",
    )
    first_writer = ContextProfile.all_objects.get(pk=profile.pk)
    stale_writer = ContextProfile.all_objects.get(pk=profile.pk)

    first_writer.instructions = "Published edit"
    first_writer.save()
    stale_writer.instructions = "Stale replacement"

    with pytest.raises(ContextProfileContractConflict):
        stale_writer.save()

    profile.refresh_from_db()
    assert profile.instructions == "Published edit"
    assert profile.contract_version == 2


@pytest.mark.django_db
def test_context_profile_engine_filter_remains_tenant_scoped(
    authenticated_client, organization, organization_two
):
    ContextProfile.all_objects.create(
        organization=organization,
        name="Outbound",
        slug="outbound",
        applies_to_engines=["outbound_engine"],
    )
    ContextProfile.all_objects.create(
        organization=organization,
        name="Research",
        slug="research",
        applies_to_engines=["research_engine"],
    )
    ContextProfile.all_objects.create(
        organization=organization_two,
        name="Other tenant outbound",
        slug="other-outbound",
        applies_to_engines=["outbound_engine"],
    )

    response = authenticated_client.get(
        reverse("context_profiles:context-profile-list"),
        {"engine": "outbound_engine"},
    )

    assert response.status_code == status.HTTP_200_OK
    assert [row["slug"] for row in _items(response)] == ["outbound"]


@pytest.mark.django_db
def test_context_profiles_are_org_scoped(authenticated_client, organization, organization_two):
    ContextProfile.all_objects.create(
        organization=organization_two,
        name="Other Org Motion",
        slug="other-org-motion",
        profile_type="motion",
    )
    ContextProfile.all_objects.create(
        organization=organization,
        name="Own Motion",
        slug="own-motion",
        profile_type="motion",
    )

    response = authenticated_client.get(
        reverse("context_profiles:context-profile-list")
    )

    assert response.status_code == status.HTTP_200_OK
    names = {row["name"] for row in _items(response)}
    assert names == {"Own Motion"}


@pytest.mark.django_db
def test_context_profiles_surface_filter_is_backend_portable(authenticated_client, organization):
    ContextProfile.all_objects.create(
        organization=organization,
        name="Global Default",
        slug="global-default",
        profile_type="general",
        applies_to_surfaces=[],
    )
    ContextProfile.all_objects.create(
        organization=organization,
        name="Sequence Motion",
        slug="sequence-motion",
        profile_type="motion",
        applies_to_surfaces=["sequence_builder"],
    )
    ContextProfile.all_objects.create(
        organization=organization,
        name="Research Motion",
        slug="research-motion",
        profile_type="motion",
        applies_to_surfaces=["research_chat"],
    )

    response = authenticated_client.get(
        reverse("context_profiles:context-profile-list"),
        {"surface": "sequence_builder"},
    )

    assert response.status_code == status.HTTP_200_OK
    names = {row["name"] for row in _items(response)}
    assert names == {"Global Default", "Sequence Motion"}


@pytest.mark.django_db
def test_member_cannot_write_context_profile(authenticated_client):
    response = authenticated_client.post(
        reverse("context_profiles:context-profile-list"),
        {"name": "Blocked", "slug": "blocked", "profile_type": "motion"},
        format="json",
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_setting_new_default_unsets_previous_default(admin_client, organization):
    first = ContextProfile.all_objects.create(
        organization=organization,
        name="Default One",
        slug="default-one",
        profile_type="motion",
        is_default=True,
    )
    second = ContextProfile.all_objects.create(
        organization=organization,
        name="Default Two",
        slug="default-two",
        profile_type="motion",
        is_default=False,
    )

    response = admin_client.patch(
        reverse("context_profiles:context-profile-detail", args=[second.id]),
        {"is_default": True},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.is_default is False
    assert second.is_default is True


@pytest.mark.django_db
def test_canonical_context_profiles_route_is_the_only_route(admin_client):
    canonical = reverse("context_profiles:context-profile-list")

    assert canonical == "/api/v1/context-profiles/"
    # The path the frontend client already calls for the picker
    # (``/context-profiles/selection/?surface=..&engine=..`` on the /api/v1 base).
    assert reverse("context_profiles:context-profile-selection") == (
        "/api/v1/context-profiles/selection/"
    )

    canonical_response = admin_client.get(canonical)
    legacy_response = admin_client.get("/api/v1/ai-learning/context-profiles/")

    assert canonical_response.status_code == status.HTTP_200_OK
    assert legacy_response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_sequence_builder_selection_is_safe_and_outbound_eligible(
    authenticated_client, organization
):
    ContextProfile.all_objects.create(
        organization=organization,
        name="Beta Outbound",
        slug="beta-outbound",
        profile_type="offering",
        applies_to_surfaces=["sequence_builder", "content_generation"],
        applies_to_engines=["outbound_engine"],
        instructions="protected instructions",
        constraints={"protected": True},
        source_overrides={"protected": True},
        metadata={"protected": True},
        is_active=True,
    )
    ContextProfile.all_objects.create(
        organization=organization,
        name="Inactive",
        slug="inactive",
        applies_to_surfaces=["sequence_builder"],
        applies_to_engines=["outbound_engine"],
        is_active=False,
    )
    ContextProfile.all_objects.create(
        organization=organization,
        name="Builder only",
        slug="builder-only",
        applies_to_surfaces=["sequence_builder"],
        applies_to_engines=["outbound_engine"],
        is_active=True,
    )

    response = authenticated_client.get(
        reverse("context_profiles:context-profile-selection")
    )

    assert response.status_code == status.HTTP_200_OK
    assert set(response.data[0]) == {
        "id",
        "slug",
        "name",
        "profile_type",
        "is_active",
        "outbound_eligible",
        "contract_revision",
    }
    assert response.data[0]["slug"] == "beta-outbound"
    assert response.data[0]["outbound_eligible"] is True
    assert len(response.data) == 1


def _v3_launch():
    return {
        **default_launch_requirements(),
        "schema_version": "context-profile-launch.v3",
        "authoring_required_context_source_keys": [],
    }


def _stored_profile_state(organization):
    from copy import deepcopy

    return deepcopy(
        list(ContextProfile._base_manager.filter(organization=organization).order_by("id").values())
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change",
    [
        {"name": "Changed", "is_default": True},
        {"launch_requirements": default_launch_requirements(), "name": "Downgraded"},
        {"launch_requirements": _v3_launch()},
    ],
)
def test_api_off_blocks_stored_v3_mixed_patch_atomically(
    admin_client, organization, settings, change
):
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    profile = ContextProfile.all_objects.create(
        organization=organization, name="Stored", slug="stored", launch_requirements=_v3_launch()
    )
    before = _stored_profile_state(organization)
    url = reverse("context_profiles:context-profile-detail", args=[profile.pk])
    assert admin_client.get(url).status_code == 200
    response = admin_client.patch(url, change, format="json")
    assert response.status_code == 400
    assert "context_profile_v3_write_disabled" in str(response.data)
    assert _stored_profile_state(organization) == before


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [False, True])
def test_api_v3_add_and_upgrade_follow_gate(admin_client, organization, settings, enabled):
    settings.COLLABORATIVE_AUTHORING_ENABLED = enabled
    url = reverse("context_profiles:context-profile-list")
    response = admin_client.post(
        url, {"name": "New", "slug": "new-v3", "launch_requirements": _v3_launch()}, format="json"
    )
    assert response.status_code == (201 if enabled else 400)
    profile = ContextProfile.all_objects.create(
        organization=organization, name="Existing", slug="existing-v2"
    )
    response = admin_client.patch(
        reverse("context_profiles:context-profile-detail", args=[profile.pk]),
        {"launch_requirements": _v3_launch()},
        format="json",
    )
    assert response.status_code == (200 if enabled else 400)
    profile.refresh_from_db()
    assert profile.launch_requirements["schema_version"] == (
        "context-profile-launch.v3" if enabled else "context-profile-launch.v2"
    )


@pytest.mark.django_db
def test_api_off_rechecks_stored_state_after_validation(organization, settings):
    from context_profiles.serializers import ContextProfileSerializer
    from rest_framework.exceptions import ValidationError

    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    profile = ContextProfile.all_objects.create(organization=organization, name="Original", slug="race")
    serializer = ContextProfileSerializer(profile, data={"name": "Submitted"}, partial=True)
    assert serializer.is_valid(), serializer.errors
    # An authorized ON writer wins between validation and the locked save.
    ContextProfile.all_objects.filter(pk=profile.pk).update(
        launch_requirements=_v3_launch(), contract_version=2
    )
    before = _stored_profile_state(organization)
    with pytest.raises(ValidationError, match="context_profile_v3_write_disabled"):
        serializer.save()
    assert _stored_profile_state(organization) == before


@pytest.mark.django_db
def test_api_v2_default_cannot_indirectly_demote_v3_off(admin_client, organization, settings):
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    ContextProfile.all_objects.create(
        organization=organization,
        name="V3 default",
        slug="v3-default",
        is_default=True,
        launch_requirements=_v3_launch(),
    )
    before = _stored_profile_state(organization)
    response = admin_client.post(
        reverse("context_profiles:context-profile-list"),
        {"name": "Indirect", "slug": "indirect", "is_default": True},
        format="json",
    )
    assert response.status_code == 400
    assert _stored_profile_state(organization) == before


def _admin_form_payload(organization, *, policy=None):
    import json
    from context_profiles.models import (
        default_dimension_filters,
        default_source_rules,
        default_conflict_policy,
    )

    return {
        "organization": str(organization.pk),
        "name": "Admin profile",
        "slug": "admin-profile",
        "profile_type": "general",
        "contract_version": "1",
        "is_active": "on",
        "applies_to_engines": "[]",
        "applies_to_surfaces": "[]",
        "constraints": "{}",
        "source_overrides": "{}",
        "metadata": "{}",
        "launch_requirements": json.dumps(
            policy if policy is not None else default_launch_requirements()
        ),
        "dimension_filters": json.dumps(default_dimension_filters()),
        "source_rules": json.dumps(default_source_rules()),
        "conflict_policy": json.dumps(default_conflict_policy()),
        "_save": "Save",
    }


# ---------------------------------------------------------------------------
# The admin gate, driven through the form rather than through an admin URL.
#
# The destination project settings do not install ``django.contrib.admin`` (see
# AGENTS.md), so there is neither an admin URLconf to POST to nor a mounted
# ``admin.site``. The decision under test is not the admin's HTML: it is that
# the admin gate refuses a v3 write while the authoring gate is OFF, uses the
# trusted original instance for the organization rather than the submitted one,
# and re-checks under the row lock at save time. All three live in
# ``admin_gate``, which is importable without the admin app, and its
# ``ContextProfileAdmin`` can be bound to a stand-alone ``AdminSite()``.
# ---------------------------------------------------------------------------


def _registered_admin():
    """The app's ModelAdmin bound to a stand-alone site.

    ``django.contrib.admin`` is not installed in this tree, so ``admin.site``
    cannot resolve; a directly constructed ``AdminSite()`` can, and the
    ``save_model`` under test does not consult the site it is bound to.
    """

    from django.contrib.admin.sites import AdminSite

    from context_profiles.admin_gate import ContextProfileAdmin

    return ContextProfileAdmin(ContextProfile, AdminSite())


def _admin_form(organization, *, instance=None, policy=None, **overrides):
    from context_profiles.admin_gate import ContextProfileAdminForm

    data = _admin_form_payload(organization, policy=policy)
    data.update(overrides)
    return ContextProfileAdminForm(instance=instance, data=data)


@pytest.mark.django_db
@pytest.mark.parametrize("enabled,version", [(False, 2), (False, 3), (True, 3)])
def test_registered_admin_form_admits_or_refuses_the_add_door(organization, settings, enabled, version):
    from context_profiles.admin_gate import ContextProfileAdminForm

    settings.COLLABORATIVE_AUTHORING_ENABLED = enabled
    assert _registered_admin().form is ContextProfileAdminForm

    policy = _v3_launch() if version == 3 else default_launch_requirements()
    form = _admin_form(organization, policy=policy)

    allowed = enabled or version == 2
    assert form.is_valid() is allowed, form.errors
    if not allowed:
        assert "context_profile_v3_write_disabled" in str(form.errors)
        assert ContextProfile.all_objects.filter(organization=organization).count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["echo", "omitted", "downgrade", "upgrade"])
def test_registered_admin_off_change_refuses_entire_form(organization, settings, mode):
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    initial = default_launch_requirements() if mode == "upgrade" else _v3_launch()
    profile = ContextProfile.all_objects.create(
        organization=organization,
        name="Original",
        slug="admin-profile",
        launch_requirements=initial,
    )
    before = _stored_profile_state(organization)
    overrides = {"name": "Changed", "is_default": "on"}
    if mode == "omitted":
        form = _admin_form(organization, instance=profile, policy=_v3_launch(), **overrides)
        form.data.pop("launch_requirements", None)
    elif mode == "downgrade":
        form = _admin_form(
            organization,
            instance=profile,
            policy=default_launch_requirements(),
            **overrides,
        )
    else:
        form = _admin_form(organization, instance=profile, policy=_v3_launch(), **overrides)

    assert form.is_valid() is False
    assert "context_profile_v3_write_disabled" in str(form.errors)
    assert _stored_profile_state(organization) == before


@pytest.mark.django_db
def test_registered_admin_on_change_and_locked_save_recheck(organization, settings):
    from django.core.exceptions import PermissionDenied
    from django.test import RequestFactory

    settings.COLLABORATIVE_AUTHORING_ENABLED = True
    registered = _registered_admin()
    profile = ContextProfile.all_objects.create(
        organization=organization,
        name="Original",
        slug="admin-profile",
        launch_requirements=_v3_launch(),
    )
    form = _admin_form(organization, instance=profile, policy=_v3_launch(), name="Allowed")
    assert form.is_valid(), form.errors
    registered.save_model(
        RequestFactory().post("/admin/"), form.save(commit=False), form, True
    )
    profile.refresh_from_db()
    assert profile.name == "Allowed"

    # Save-boundary guard is on the registered admin, not a stand-in form.
    form = _admin_form(organization, instance=profile, policy=_v3_launch(), name="Later")
    assert form.is_valid(), form.errors
    profile.name = "Later"
    obj = form.save(commit=False)
    settings.COLLABORATIVE_AUTHORING_ENABLED = False
    before = _stored_profile_state(organization)
    with pytest.raises(PermissionDenied, match="context_profile_v3_write_disabled"):
        registered.save_model(RequestFactory().post("/admin/"), obj, form, True)
    assert _stored_profile_state(organization) == before


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [False, True])
def test_registered_admin_move_attempt_cannot_change_tenant_or_defaults(
    organization, organization_two, settings, enabled
):
    settings.COLLABORATIVE_AUTHORING_ENABLED = enabled
    profile = ContextProfile.all_objects.create(
        organization=organization, name="Original", slug="admin-profile"
    )
    before = _stored_profile_state(organization)
    foreign_before = _stored_profile_state(organization_two)

    form = _admin_form(organization_two, instance=profile, is_default="on")

    assert form.is_valid() is False
    assert "context_profile_organization_change_forbidden" in str(form.errors)
    assert _stored_profile_state(organization) == before
    assert _stored_profile_state(organization_two) == foreign_before
