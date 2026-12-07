"""Bind the platform baseline Context Profile to the ``research_engine`` surface.

WHY A TWO-BRANCH FILTER AND NOT ``0004``'S SHAPE
------------------------------------------------
``0004`` matched exactly one row shape because exactly one existed. That is no
longer true. ``PROVISIONING_CONTRACT`` was bumped to v2 in the same change that
shipped ``0004``, so two untouched platform baselines now live in the field and
they differ in precisely two fields:

* **A** — created before that change and advanced by ``0004``:
  ``contract_version=2`` with ``metadata["provisioning_contract"]`` still
  reading v1, because ``0004`` updated the surfaces and the revision but never
  the metadata.
* **B** — created since by ``ensure_default_context_profile``:
  ``contract_version=1`` (the model default; ``ContextProfile.save()`` does not
  bump on the create path) with ``metadata["provisioning_contract"]`` reading
  v2.

Every other baseline field is identical across the two, so the filter below
enumerates only that pair and exact-matches everything else. A single-branch
filter mirroring ``0004`` would match one population and silently no-op on the
other while its own test passed.

WHY ``F("contract_version") + 1`` AND NOT A LITERAL
---------------------------------------------------
``0004`` could write ``contract_version=2`` because its single population sat at
1. With two populations a literal necessarily under- or over-writes one of them.
The revision counts edits to a row — it rides into
``selectors.resolved_knowledge_context_binding`` and into knowledge access
receipts — so it is not a schema version and A and B legitimately land on
different values (3 and 2 respectively).

WHY THE METADATA CORRECTION RIDES ALONG
---------------------------------------
``metadata["provisioning_contract"]`` is corrected to v3 in this same
``.update()`` rather than in a follow-up migration. A second pass over these
rows would mean a second ``contract_version`` increment, and each increment
invalidates replay evidence for runs that never changed. One write, one
increment. ``surface_binding_rule`` is corrected in the same write for the same
reason: the stored rule text would otherwise be false for the surface this
migration adds.

RE-RUN SAFETY
-------------
Both branches require the three-item ``applies_to_surfaces``; the post-state
carries four items, so neither branch can match a row this migration already
wrote. That matters more than it looks: B's post-state carries
``contract_version=2``, which is A's *pre*-state value, and the surface list is
what keeps a second forward pass from mistaking one for the other.
"""

from __future__ import annotations

from django.db import migrations
from django.db.models import F, Q

V2_SURFACES = ["sequence_builder", "content_generation", "aria_platform"]
V3_SURFACES = [*V2_SURFACES, "research_engine"]

BASELINE_LAUNCH_REQUIREMENTS = {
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

# Shared by both populations. Only ``provisioning_contract`` distinguishes them.
_BASELINE_RATIONALE = (
    "Platform baseline so a freshly provisioned organization can pass "
    "strict Context Profile selection and launch readiness without an "
    "operator hand-authoring the launch contract."
)
_BASELINE_AUTHORED_PROMPT_CONTENT = (
    "none: description, instructions, constraints and source_overrides "
    "are left at their model defaults because the context pack renderer "
    "emits description and instructions into the model prompt."
)
_PRE_V3_SURFACE_BINDING_RULE = (
    "A surface qualifies iff its caller populates context['organization_knowledge']."
)
_V3_SURFACE_BINDING_RULE = (
    "A surface qualifies iff every caller on it that validates the "
    "launch contract populates context['organization_knowledge'] "
    "before model I/O."
)


def _metadata(*, provisioning_contract: str, surface_binding_rule: str) -> dict:
    return {
        "provisioned_by": "context_profiles.provisioning.ensure_default_context_profile",
        "provisioning_contract": provisioning_contract,
        "rationale": _BASELINE_RATIONALE,
        "surface_binding_rule": surface_binding_rule,
        "authored_prompt_content": _BASELINE_AUTHORED_PROMPT_CONTENT,
    }


# Population A: created pre-v2, advanced by 0004, metadata left reading v1.
POPULATION_A_METADATA = _metadata(
    provisioning_contract="context-profile-default.v1",
    surface_binding_rule=_PRE_V3_SURFACE_BINDING_RULE,
)
# Population B: created by the provisioner since the v2 bump, never migrated.
POPULATION_B_METADATA = _metadata(
    provisioning_contract="context-profile-default.v2",
    surface_binding_rule=_PRE_V3_SURFACE_BINDING_RULE,
)
V3_METADATA = _metadata(
    provisioning_contract="context-profile-default.v3",
    surface_binding_rule=_V3_SURFACE_BINDING_RULE,
)

UNTOUCHED_BASELINE_POPULATIONS = Q(
    contract_version=2,
    metadata=POPULATION_A_METADATA,
) | Q(
    contract_version=1,
    metadata=POPULATION_B_METADATA,
)


def forward(apps, schema_editor):
    """Append ``research_engine`` to every untouched platform baseline shape."""

    ContextProfile = apps.get_model("context_profiles", "ContextProfile")
    using = schema_editor.connection.alias
    ContextProfile._base_manager.using(using).filter(
        UNTOUCHED_BASELINE_POPULATIONS,
        name="Organization Default",
        slug="organization-default",
        description="",
        profile_type="general",
        applies_to_surfaces=V2_SURFACES,
        applies_to_engines=[],
        launch_requirements=BASELINE_LAUNCH_REQUIREMENTS,
        instructions="",
        constraints={},
        source_overrides={},
        is_default=True,
        is_active=True,
        created_by_id__isnull=True,
        updated_by_id__isnull=True,
    ).update(
        applies_to_surfaces=V3_SURFACES,
        metadata=V3_METADATA,
        contract_version=F("contract_version") + 1,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("context_profiles", "0004_global_aria_organization_knowledge"),
    ]

    operations = [
        migrations.RunPython(forward, migrations.RunPython.noop),
    ]
