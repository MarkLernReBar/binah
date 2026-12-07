from __future__ import annotations

from django.db import migrations


V1_SURFACES = ["sequence_builder", "content_generation"]
V2_SURFACES = [*V1_SURFACES, "aria_platform"]
V1_LAUNCH_REQUIREMENTS = {
    "schema_version": "context-profile-launch.v2",
    "required_context_source_keys": ["organization_knowledge"],
    "knowledge_context": {
        "interface_identity": "organization_knowledge.knowledge.operational-context",
        "version": "v1",
        "operation": "prepare_context",
        "intent": "Use accepted, cited organization knowledge.",
        "evidence_policy": {
            "accepted_only": True,
            "include_predictions": False,
        },
        "time_horizon_seconds": 86_400,
        "budgets": {
            "max_objects": 100,
            "max_depth": 3,
            "max_live_reads": 8,
            "max_latency_ms": 10_000,
            "max_cost_usd": 1.0,
            "max_context_tokens": 12_000,
        },
        "source_weights": {},
    },
}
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


def forward(apps, schema_editor):
    """Upgrade only the untouched platform-provisioned v1 baseline."""

    ContextProfile = apps.get_model("context_profiles", "ContextProfile")
    using = schema_editor.connection.alias
    ContextProfile._base_manager.using(using).filter(
        name="Organization Default",
        slug="organization-default",
        description="",
        profile_type="general",
        applies_to_surfaces=V1_SURFACES,
        applies_to_engines=[],
        launch_requirements=V1_LAUNCH_REQUIREMENTS,
        contract_version=1,
        instructions="",
        constraints={},
        source_overrides={},
        metadata=V1_METADATA,
        is_default=True,
        is_active=True,
        created_by_id__isnull=True,
        updated_by_id__isnull=True,
    ).update(
        applies_to_surfaces=V2_SURFACES,
        contract_version=2,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("context_profiles", "0003_organization_knowledge_v2_only"),
    ]

    operations = [
        migrations.RunPython(forward, migrations.RunPython.noop),
    ]
