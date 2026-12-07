from __future__ import annotations

from copy import deepcopy

import context_profiles.models
from django.db import migrations, models

DEFAULT_LAUNCH_REQUIREMENTS = {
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


def _rename_source_key(value):
    return (
        "organization_knowledge"
        if str(value or "").strip() == "knowledge_bases"
        else str(value or "").strip()
    )


def forward(apps, schema_editor):
    ContextProfile = apps.get_model("context_profiles", "ContextProfile")
    using = schema_editor.connection.alias
    for profile in ContextProfile._base_manager.using(using).all().iterator():
        raw = profile.launch_requirements
        changed = False
        if raw in ({}, None, ""):
            normalized = deepcopy(DEFAULT_LAUNCH_REQUIREMENTS)
            changed = True
        elif not isinstance(raw, dict):
            raise RuntimeError(
                "OKL-07 refused cutover: a Context Profile launch contract is unreadable."
            )
        elif raw.get("schema_version") == "context-profile-launch.v1":
            legacy_ids = raw.get("required_knowledge_base_ids") or []
            if not isinstance(legacy_ids, list) or any(
                str(value or "").strip() for value in legacy_ids
            ):
                raise RuntimeError(
                    "OKL-07 refused cutover: a Context Profile still binds legacy "
                    "KnowledgeBase IDs."
                )
            normalized = deepcopy(DEFAULT_LAUNCH_REQUIREMENTS)
            required = [
                _rename_source_key(value)
                for value in raw.get("required_context_source_keys") or []
                if str(value or "").strip()
            ]
            normalized["required_context_source_keys"] = list(
                dict.fromkeys([*required, "organization_knowledge"])
            )
            changed = True
        elif raw.get("schema_version") == "context-profile-launch.v2":
            normalized = deepcopy(raw)
            required = normalized.get("required_context_source_keys")
            knowledge_context = normalized.get("knowledge_context")
            if not isinstance(required, list) or not isinstance(knowledge_context, dict):
                raise RuntimeError(
                    "OKL-07 refused cutover: a Context Profile v2 contract is unreadable."
                )
            renamed = [_rename_source_key(value) for value in required if str(value or "").strip()]
            normalized["required_context_source_keys"] = list(dict.fromkeys(renamed))
            budgets = knowledge_context.get("budgets")
            if not isinstance(budgets, dict) or "max_depth" not in budgets:
                raise RuntimeError(
                    "OKL-07 refused cutover: a Context Profile v2 budget is unreadable."
                )
            if (
                isinstance(budgets["max_depth"], bool)
                or not isinstance(budgets["max_depth"], int)
                or budgets["max_depth"] < 1
            ):
                raise RuntimeError("OKL-07 refused cutover: a Context Profile v2 depth is invalid.")
            if budgets["max_depth"] > 3:
                budgets["max_depth"] = 3
            changed = normalized != raw
        else:
            raise RuntimeError(
                "OKL-07 refused cutover: an unsupported Context Profile launch " "contract remains."
            )

        overrides = profile.source_overrides
        if isinstance(overrides, dict) and "knowledge_bases" in overrides:
            overrides = deepcopy(overrides)
            legacy_override = overrides.pop("knowledge_bases")
            overrides.setdefault("organization_knowledge", legacy_override)
            changed = True

        if changed:
            profile.launch_requirements = normalized
            profile.source_overrides = overrides
            profile.contract_version = max(int(profile.contract_version or 1), 1) + 1
            profile.save(
                using=using,
                update_fields=[
                    "launch_requirements",
                    "source_overrides",
                    "contract_version",
                ],
            )


class Migration(migrations.Migration):
    dependencies = [
        ("context_profiles", "0002_context_profile_launch_contract"),
    ]

    operations = [
        migrations.RunPython(forward, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="contextprofile",
            name="launch_requirements",
            field=models.JSONField(
                default=context_profiles.models.default_launch_requirements,
                help_text=(
                    "Closed Organization Knowledge context requirements used by "
                    "launch readiness."
                ),
            ),
        ),
    ]
