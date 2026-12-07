import pytest

from context_profiles import ContextProfile, compile_agent_context_pack, require_context_profile
from context_profiles.compilation import compile_agent_context_pack as compile_direct


@pytest.mark.django_db
def test_context_profile_model_lives_in_context_profiles_app(organization):
    profile = ContextProfile.all_objects.create(
        organization=organization,
        name="Default Motion",
        slug="default-motion",
        profile_type="motion",
        applies_to_surfaces=["sequence_builder"],
        instructions="Use enterprise language.",
    )

    payload = compile_agent_context_pack(
        organization,
        surface="sequence_builder",
    )

    assert payload["profile_count"] == 1
    assert payload["context_pack"]["source_count"] == 1
    assert payload["context_pack"]["sources"][0]["slug"] == profile.slug
    assert payload["context_pack"]["sources"][0]["instructions"] == profile.instructions


@pytest.mark.django_db
def test_compile_filters_profiles_by_surface(organization):
    ContextProfile.all_objects.create(
        organization=organization,
        name="Sequence Only",
        slug="sequence-only",
        profile_type="motion",
        applies_to_surfaces=["sequence_builder"],
    )
    ContextProfile.all_objects.create(
        organization=organization,
        name="Research Only",
        slug="research-only",
        profile_type="motion",
        applies_to_surfaces=["research_chat"],
    )

    payload = compile_direct(organization, surface="research_chat")

    slugs = {source["slug"] for source in payload["context_pack"]["sources"]}
    assert slugs == {"research-only"}


def test_module_exports():
    from context_profiles import __all__

    assert set(__all__) == {
        "ContextProfile",
        "compile_agent_context_pack",
        "require_context_profile",
    }
    assert callable(require_context_profile)
