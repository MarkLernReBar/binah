"""Backfill the effect ledger and purge derived action nodes (Ruling 2).

Additive-first and data-present-scoped:

1. BACKFILL: every persisted ``KnowledgeOutcomeObservation`` gains its
   claim-citable ``KnowledgeEffectLedgerEntry`` projection (child idempotency of
   the observation's key). Observations are never modified. Where the data is
   absent, nothing is invented -- empty effect/status/mode stay empty.

2. PURGE: derived ``KnowledgeGraphNode``/``KnowledgeGraphEdge`` rows that carry
   an action record leave the persisted snapshots. These rows hold no unique
   audit truth (see the graph read-model docstring) and the next snapshot build
   would drop them anyway; this migration only retires them earlier so no
   stale ready snapshot keeps serving action nodes. Accepted revisions,
   accepted relationships, and outcome observations are NOT touched.
"""

from django.db import migrations


EFFECT_RECORD_CLAIM_TYPE_SUBJECT_KEYS = (
    "claim_type:governed_action_outcome",
    "claim_type:action_informed_by_claim",
)
EFFECT_RECORD_OBJECT_TYPE_SUBJECT_KEYS = (
    "object_type:aria_action_outcome",
    "object_type:capability_action",
    "object_type:capability_invocation_receipt",
)
EFFECT_RECORD_RELATIONSHIP_TYPES = ("action_informed_by_claim",)
EFFECT_ENTRY_KEY_PREFIX = "effect:"


def _label_for_payload(payload):
    """Frozen byte-parity copy of ``lifecycle._workspace_action_label``.

    Backfilled entry labels must equal the live derivation's output for the
    same ``payload['action_key']`` so the ledger label and the frozen
    ``action`` display dict never diverge. Keep this body byte-identical to
    ``lifecycle._workspace_action_label``; the regression test in
    ``tests/test_effect_ledger.py`` pins representative keys to enforce it.
    """

    parts = str((payload or {}).get("action_key") or "").strip().split(".")
    if len(parts) >= 2:
        module_key, capability_key = parts[-3:-1] if len(parts) >= 3 else ("", parts[-2])
        words = [word for word in capability_key.split("_") if word]
        module_prefix = module_key.split("_", 1)[0]
        if words and module_prefix and words[0] == module_prefix:
            words.pop(0)
        if words and words[-1] == "versioning":
            words[-1] = "version"
        if words:
            return " ".join(words).title()
    return "Governed action"


def backfill_effect_ledger(apps, schema_editor):
    observation_model = apps.get_model(
        "organization_knowledge", "KnowledgeOutcomeObservation"
    )
    entry_model = apps.get_model(
        "organization_knowledge", "KnowledgeEffectLedgerEntry"
    )
    for observation in observation_model.all_objects.all().iterator():
        idempotency_key = f"{EFFECT_ENTRY_KEY_PREFIX}{observation.idempotency_key}"
        if entry_model.all_objects.filter(
            organization_id=observation.organization_id,
            idempotency_key=idempotency_key,
        ).exists():
            continue
        payload = observation.payload if isinstance(observation.payload, dict) else {}
        subject = observation.subject if isinstance(observation.subject, dict) else {}
        execution = (
            observation.execution if isinstance(observation.execution, dict) else {}
        )
        entry_model.all_objects.create(
            organization_id=observation.organization_id,
            source_observation=observation,
            label=_label_for_payload(payload),
            effect=str(payload.get("effect") or ""),
            status=str(payload.get("status") or ""),
            mode=str(payload.get("mode") or ""),
            actor_ref=f"legacy:{observation.observer_key}"[:255],
            receipt_ref=str(observation.action_receipt_ref or "").strip(),
            context_receipt_ref=str(observation.context_receipt_ref or "").strip(),
            subject_ref=str(subject.get("canonical_id") or observation.id),
            occurred_at=observation.occurred_at,
            payload=dict(payload),
            payload_hash=observation.payload_hash,
            idempotency_key=idempotency_key,
        )


def purge_derived_action_nodes(apps, schema_editor):
    node_model = apps.get_model("organization_knowledge", "KnowledgeGraphNode")
    edge_model = apps.get_model("organization_knowledge", "KnowledgeGraphEdge")

    doomed_nodes = node_model.all_objects.filter(
        subject_key__in=EFFECT_RECORD_CLAIM_TYPE_SUBJECT_KEYS
        + EFFECT_RECORD_OBJECT_TYPE_SUBJECT_KEYS
    ) | node_model.all_objects.filter(
        subject_key__regex=(
            r"^entity:(aria_action_outcome|capability_action|capability_invocation_receipt):"
        ),
    )
    doomed_ids = list(doomed_nodes.values_list("id", flat=True))
    if doomed_ids:
        # Node deletion cascades their incident edges (source_node/target_node FKs).
        node_model.all_objects.filter(id__in=doomed_ids).delete()
    edge_model.all_objects.filter(
        relationship_type__in=EFFECT_RECORD_RELATIONSHIP_TYPES
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("organization_knowledge", "0014_effect_ledger_entry"),
    ]

    operations = [
        migrations.RunPython(backfill_effect_ledger, migrations.RunPython.noop),
        migrations.RunPython(purge_derived_action_nodes, migrations.RunPython.noop),
    ]