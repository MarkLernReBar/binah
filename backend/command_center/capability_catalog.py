"""Explicit AIP-02 declarations used to build versioned capability action specs.

Nothing in this inventory is inferred from action names or module ownership.
Every current runtime action is named here so effect and safety changes require
an intentional contract edit and a catalog parity review.
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from pydantic import JsonValue

# A leaf module (no model or ORM import at its top), so the catalog stays
# import-safe. That same rule forbids importing a domain package here, so the two
# domain values this catalog publishes are pinned locally. Each pin is held to its
# domain source by a test in this app, so the domain constant cannot move without
# a red test:
#   _LANE_STATUS_KEYS ........ command_center.tests.test_lane_metrics_catalog_schema
#   _RESEARCH_FANOUT_CEILING . command_center.tests.test_research_quantity_ceiling_schema
_LANE_STATUS_KEYS: tuple[str, ...] = (
    "paused",
    "cant_fill",
    "sequence_inactive",
    "needs_retry",
    "needs_review",
    "crm_mapping_failed",
    "out_of_supply",
    "filling",
    "full",
)
_RESEARCH_FANOUT_CEILING = 100

# A leaf module (no model or ORM import at its top), so the catalog stays
# import-safe. That same rule forbids importing a domain package here, so the two
# domain values this catalog publishes are pinned locally. Each pin is held to its
# domain source by a test in this app, so the domain constant cannot move without
# a red test:
#   _LANE_STATUS_KEYS ........ command_center.tests.test_lane_metrics_catalog_schema
#   _RESEARCH_FANOUT_CEILING . command_center.tests.test_research_quantity_ceiling_schema
_LANE_STATUS_KEYS: tuple[str, ...] = (
    "paused",
    "cant_fill",
    "sequence_inactive",
    "needs_retry",
    "needs_review",
    "crm_mapping_failed",
    "out_of_supply",
    "filling",
    "full",
)
_RESEARCH_FANOUT_CEILING = 100

_READ = {"effect": "read", "mode": "sync", "write_mode_floor": "read_only"}
_LOCAL = {"effect": "local_write", "mode": "sync", "write_mode_floor": "dry_run"}
_PROVIDER = {
    "effect": "provider_write",
    "mode": "sync",
    "write_mode_floor": "dry_run",
}


def _decl(
    policy: Mapping[str, str],
    *,
    version: int = 1,
    providers: tuple[str, ...] = (),
    system_grants: tuple[str, ...] = (),
) -> dict[str, Any]:
    effect = policy["effect"]
    is_read = effect == "read"
    return {
        "version": version,
        **policy,
        "provider_keys": providers,
        "system_grants": system_grants,
        "idempotency": {
            "required": not is_read,
            "scope": "none" if is_read else "per_run",
            "key_source": "not_applicable" if is_read else "request_hash",
        },
        "receipt": {
            "required": True,
            "statuses": ("succeeded", "denied", "failed", "pending"),
        },
        "readback": {
            "required": not is_read,
            "kind": "module_result" if is_read else "effect_receipt",
        },
        "redaction": {
            "request_fields": (
                "access_token",
                "api_key",
                "authorization",
                "password",
                "provider_secret",
                "refresh_token",
                "secret",
                "token",
            ),
            "result_fields": (
                "access_token",
                "api_key",
                "authorization",
                "password",
                "provider_secret",
                "refresh_token",
                "secret",
                "token",
            ),
            "error_fields": ("details",),
        },
        "observability": {
            "event_name": "capability.invocation",
            "trace_fields": (
                "org_id",
                "action_key",
                "action_version",
                "principal_kind",
                "request_hash",
                "receipt_id",
                "status",
            ),
        },
        "mixed_initiative": {
            "intent": "Explain the intended action and its scope before execution.",
            "progress": "Show the current execution state without exposing raw arguments.",
            "consequence": "Explain the durable or external consequence before commitment.",
            "readback": "Present the verified result and receipt after execution.",
            "approval": "State whether approval is required and why.",
            "cancellation": "Offer cancellation when the action remains cancellable.",
            "artifacts": "Link generated artifacts through governed receipt references.",
        },
    }


def _closed_union_object(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Close a combinator-rooted union at the top level without changing it.

    Every published request/result/error schema must stand alone as a closed
    object: ``type: object``, a ``properties`` dict and
    ``additionalProperties: false``. A Pydantic union (the brief adapters) or a
    hand-written variant list roots the schema at ``oneOf``/``anyOf`` instead,
    which reads as an open contract even though every branch is closed.

    The branch constraint stays in the sibling combinator, exactly as the
    capacitor configuration schemas already do. The envelope only declares the
    union of the branch properties, so ``additionalProperties: false`` can close
    the top level. The set of accepted instances is unchanged: a branch still
    forbids a sibling's field through its own closed shape, and a property that
    differs between branches is the union of those shapes.
    """

    result = deepcopy(dict(schema))
    combinator = next(
        (name for name in ("oneOf", "anyOf") if isinstance(result.get(name), list)),
        None,
    )
    if combinator is None:
        return result

    variants = result[combinator]
    property_order: list[str] = []
    property_shapes: dict[str, list[Any]] = {}
    for variant in variants:
        if not isinstance(variant, Mapping):
            continue
        for name, subschema in variant.get("properties", {}).items():
            shapes = property_shapes.setdefault(name, [])
            if not shapes:
                property_order.append(name)
            if subschema not in shapes:
                shapes.append(subschema)

    result["type"] = "object"
    result["properties"] = {
        name: (
            property_shapes[name][0]
            if len(property_shapes[name]) == 1
            else {"anyOf": property_shapes[name]}
        )
        for name in property_order
    }
    result["additionalProperties"] = False
    return result


ACTION_DECLARATIONS: dict[str, dict[str, Any]] = {
    "ai_video.video_generation_requests.read": _decl(_READ),
    "ai_video.video_generation_requests.write": _decl(_LOCAL),
    "analytics.attribution_summary.read": _decl(_READ, system_grants=("analytics_reader",)),
    "analytics.home_overview.read": _decl(_READ),
    "analytics.outcome_reporting.read": _decl(_READ, system_grants=("analytics_reader",)),
    # The delivery rates the sequence-detail truth path already computes
    # (sequences/services/sequence_detail_truth.py) were unreachable through the
    # capability door, so "what's my reply rate" had no action to answer it.
    # This read only surfaces those computed rates; it adds no analytics math and
    # writes nothing.
    "analytics.sequence_performance_rates.read": _decl(_READ, system_grants=("analytics_reader",)),
    "approvals.approval_queue.read": _decl(
        _READ,
        system_grants=("command_center_projection", "outbound_engine_reader"),
    ),
    "approvals.approval_queue.write": _decl(
        _LOCAL,
        system_grants=("approval_scheduler", "command_center_approval_escalation"),
    ),
    "approvals.human_review_queue.read": _decl(_READ),
    "approvals.human_review_queue.write": _decl(_LOCAL),
    # Lane PC2 (D55): one approval's full draft, as the approval page shows it.
    # Read only, no system grants: the read is scoped to a signed-in actor.
    "approvals.approval_draft.read": _decl(_READ),
    "command_center_control_plane.episodic_approval.read": _decl(_READ),
    "command_center_control_plane.episodic_approval.write": _decl(_LOCAL),
    "command_center_control_plane.pilot_mandate_governance.read": _decl(_READ),
    "command_center_control_plane.pilot_mandate_governance.write": _decl(_LOCAL),
    "organization_knowledge.maintenance_decision.write": _decl(_LOCAL),
    "organization_knowledge.brain_note.write": _decl(_LOCAL),
    "capacitor.capacity_audit_evidence.read": _decl(_READ, system_grants=("capacitor_projection",)),
    "capacitor.capacity_decision.read": _decl(_READ),
    "capacitor.capacity_configuration.write": _decl(_LOCAL),
    "capacitor.capacity_priority_override.read": _decl(_READ),
    "capacitor.capacity_priority_override.write": _decl(_LOCAL),
    "capacitor.capacity_recommendation.read": _decl(_READ, system_grants=("capacitor_projection",)),
    "capacitor.capacity_rep_activity.read": _decl(_READ),
    "capacitor.capacity_rep_budget.read": _decl(_READ),
    "capacitor.capacity_rep_budget.write": _decl(_LOCAL),
    "capacitor.capacity_run_history.read": _decl(
        _READ,
        system_grants=("capacitor_projection",),
    ),
    "capacitor.capacity_target_evidence.read": _decl(_READ),
    "churn.churn_signal_detection.read": _decl(
        _READ, system_grants=("churn_reader", "churn_workflow")
    ),
    "churn.job_change_monitoring.read": _decl(
        _READ, system_grants=("churn_reader", "churn_workflow")
    ),
    "churn.job_change_monitoring.write": _decl(_LOCAL, system_grants=("churn_workflow",)),
    "context_profiles.agent_context_pack_compilation.read": _decl(
        _READ, system_grants=("ai_learning",)
    ),
    "context_profiles.learning_signal_processing.read": _decl(
        _READ, system_grants=("ai_learning",)
    ),
    "context_profiles.learning_signal_processing.write": _decl(
        _LOCAL, system_grants=("ai_learning",)
    ),
    "integrations.contacts_read.read": _decl(
        _READ, providers=("crm_provider",), system_grants=("integration_ops",)
    ),
    "integrations.data_movement_observability.read": _decl(
        _READ, system_grants=("integration_ops",)
    ),
    "integrations.email_send.read": _decl(
        _READ, providers=("mailgun",), system_grants=("integration_ops",)
    ),
    "integrations.email_send.write": _decl(
        _PROVIDER,
        providers=("mailgun",),
        system_grants=(
            "sequence_email_send_task",
            "ai_video_worker",
            "g10_quota_denial_probe",
        ),
    ),
    "integrations.provider_configuration.write": _decl(_LOCAL),
    "integrations.provider_health.read": _decl(_READ, system_grants=("integration_ops",)),
    "integrations.provider_write_plan.write": _decl(
        _LOCAL,
        providers=("crm_provider", "mailgun"),
        system_grants=(
            "hubspot_provider_write_safety",
            "integration_ops",
            "mailgun_live_send_write_safety",
        ),
    ),
    "integrations.tasks_write.read": _decl(
        _READ, providers=("crm_provider",), system_grants=("integration_ops",)
    ),
    "integrations.tasks_write.write": _decl(
        _PROVIDER,
        providers=("crm_provider",),
        system_grants=(
            "manual_crm_task_reconciliation",
            "manual_crm_task_outbox_dispatch",
            "manual_crm_task_write_task",
            "g10_quota_denial_probe",
        ),
    ),
    # Dispatch-time re-authorization is its own capability, never a second
    # action under tasks_write: capacity_key and quota_meter_key are
    # capability-level fields, so only a separate contract can decline both
    # without disarming the pre-enqueue tasks_write door.  _PROVIDER, never
    # _LOCAL, because _enforce_write_mode_floor returns early for run=None only
    # on local_write and this door must stay refused without a run.
    "integrations.tasks_write_reauthorization.write": _decl(
        _PROVIDER,
        providers=("crm_provider",),
        system_grants=("manual_crm_task_outbox_dispatch",),
    ),
    "lanes_refill.refill_allocation.apply": _decl(
        _LOCAL,
        system_grants=("capacitor_nightly_allocation", "lanes_runtime"),
    ),
    "lanes_refill.refill_materialization.apply": _decl(
        _LOCAL,
        system_grants=(
            "sequence_readiness_materialization_runtime",
            "lanes_refill_materialization_runtime",
        ),
    ),
    "lanes_refill.refill_supply.apply": _decl(
        _LOCAL,
        system_grants=("sequence_readiness_materialization_runtime",),
    ),
    "lanes_refill.refill_supply.read": _decl(_READ, system_grants=("lanes_runtime",)),
    # The one-call answer to "which lanes need attention?". A status question used
    # to need discovery, a describe and then a filtered list read (or an
    # unbounded summary that carries no attention field at all); the typed read
    # below returns the totals and the flagged lanes themselves.
    "lanes_refill.lane_attention.read": _decl(_READ),
    "lanes_refill.operator_workspace.read": _decl(_READ),
    "lanes_refill.operator_preflight.read": _decl(_READ),
    "lanes_refill.operator_configuration.write": _decl(_LOCAL),
    "lanes_refill.candidate_review.write": _decl(_LOCAL),
    "lanes_refill.lane_contract.read": _decl(_READ),
    "lanes_refill.lane_contract.write": _decl(_LOCAL),
    "research_tables.materialization_audit.apply": _decl(
        _LOCAL,
        system_grants=(
            "research_materialization_source_audit",
            "research_materialization_readback_audit",
        ),
    ),
    "research_tables.readiness_supply.apply": _decl(
        _LOCAL,
        system_grants=("research_campaign_materialization",),
    ),
    "research_tables.research_database.read": _decl(_READ),
    "research_tables.readiness_supply.read": _decl(
        _READ,
        system_grants=("outbound_engine_reader",),
    ),
    "research_tables.research_blueprint_explanation.read": _decl(_READ),
    "research_tables.research_campaign_control.read": _decl(_READ),
    "research_tables.research_campaign_control.write": _decl(_LOCAL),
    "research_tables.research_shortage_replenishment.read": _decl(
        _READ,
        system_grants=("lanes_shortage_replenishment",),
    ),
    "research_tables.research_shortage_replenishment.write": _decl(
        _LOCAL,
        system_grants=("lanes_shortage_replenishment",),
    ),
    "research_tables.research_filter_dimension_catalog.read": _decl(
        _READ,
        system_grants=("lanes_filter_catalog_reader",),
    ),
    "research_tables.research_gap_research.write": _decl(_LOCAL),
    "research_tables.research_bulk_enrich.write": _decl(_LOCAL),
    "research_tables.research_delivery.read": _decl(_READ),
    "research_tables.research_delivery.write": _decl(_LOCAL),
    "research_tables.research_operational_summary.read": _decl(
        _READ,
        system_grants=("command_center_projection",),
    ),
    "research_tables.research_promotion_proposal.write": _decl(_LOCAL, version=2),
    "research_tables.research_proof_evidence.read": _decl(
        _READ,
        system_grants=("command_center_projection",),
    ),
    "research_tables.research_truth_explanation.read": _decl(_READ, version=2),
    "research_tables.research_execution_configuration.read": _decl(_READ),
    "research_tables.research_execution_configuration.write": _decl(_LOCAL),
    "sequence_builder.readiness_candidate_acceptance.apply": _decl(
        _LOCAL,
        system_grants=("sequence_readiness_candidate_acceptance_runtime",),
    ),
    "sequence_builder.sequence_draft_management.read": _decl(
        _READ,
        version=2,
        system_grants=("outbound_engine_reader",),
    ),
    "sequence_builder.sequence_draft_management.write": _decl(_LOCAL, version=3),
    "sequence_builder.enrollment_candidates.read": _decl(
        _READ,
        system_grants=("outbound_engine_reader",),
    ),
    "sequence_builder.sequence_enrollment_state.read": _decl(
        _READ,
        system_grants=("sequence_scheduler", "cadence_worker", "churn_workflow"),
    ),
    "sequence_builder.sequence_enrollment_state.write": _decl(
        _LOCAL,
        system_grants=("sequence_scheduler", "cadence_worker", "churn_workflow"),
    ),
    "sequence_builder.sequence_operational_summary.read": _decl(
        _READ,
        system_grants=("command_center_projection", "outbound_engine_reader"),
    ),
    "workspace_collaboration.workspace_artifact_versioning.read": _decl(_READ),
    "workspace_collaboration.workspace_artifact_versioning.write": _decl(_LOCAL),
    "workspace_collaboration.workspace_collaboration_management.read": _decl(
        _READ,
        system_grants=("primary_research_scope",),
    ),
    "workspace_collaboration.workspace_collaboration_management.write": _decl(_LOCAL),
}


# Explicit bounded top-level fields.  The schema builder assigns conservative
# JSON types from field names and rejects every unlisted field.
COMMON_REQUEST_FIELDS = (
    "budget_key",
    "capacity_requested",
    "engine_key",
    "idempotency_key",
    "limit",
    "mode",
    "operation",
    "quota_requested",
    "run_id",
    "since",
)

MODULE_FIELDS: dict[str, tuple[str, ...]] = {
    "ai_video": (
        "analysis_data",
        "analysis_source_id",
        "approved_at",
        "approved_by",
        "audio_url",
        "client",
        "client_id",
        "code",
        "completed_at",
        "contact",
        "contact_email",
        "contact_id",
        "count",
        "created_at",
        "error_message",
        "failure_class",
        "failure_reason",
        "file_size_bytes",
        "generation_mode",
        "hard_copy_url",
        "id",
        "next_page",
        "message",
        "ordering",
        "output",
        "output_id",
        "page",
        "page_size",
        "pipeline_stage",
        "previous_page",
        "priority",
        "processing_started_at",
        "queued_at",
        "rep",
        "request",
        "request_id",
        "rejected_at",
        "rejected_by",
        "rejection_reason",
        "resolution",
        "results",
        "retry_count",
        "search",
        "script_content",
        "script_version",
        "sent_at",
        "regenerate_available",
        "seo_fallback_available",
        "sequence",
        "sequence_step",
        "status",
        "source",
        "start",
        "end",
        "summary_company_name",
        "summary_contact_name",
        "summary_contact_title",
        "summary_market_area",
        "summary_opportunity_monthly",
        "summary_portfolio_units",
        "summary_primary_url",
        "summary_seo_average_score",
        "summary_seo_overall_grade",
        "summary_seo_pages_reviewed",
        "summary_seo_priority_fixes",
        "template",
        "template_id",
        "template_type",
        "thumbnail_url",
        "updated_at",
        "used_fallback",
        "variant",
        "voice_policy",
        "voice_source",
        "voice_timestamps",
        "video_url",
        "warnings",
        "word",
        "duration_seconds",
        "edited_at",
        "edited_by",
        "landing_page_hash",
        "landing_page_url",
    ),
    "analytics": (
        "id",
        "latest",
        "metrics",
        "rollup_date",
        "sequence_id",
        "sequence_name",
        "total_bounced",
        "total_delivered",
        "total_replied",
        "total_sent",
    ),
    "approvals": (
        "actor_user_id",
        "approval_assignment_id",
        "assigned_approver_id",
        "assignment",
        "assigned_approver",
        "assigned_approver_name",
        "assignment_ids",
        "assignments",
        "content_owner",
        "content_owner_id",
        "content_owner_name",
        "content_proposal",
        "content_proposal_id",
        "created_at",
        "due_at",
        "decision_status",
        "engine_key",
        "engine_run_id",
        "include_control_plane_assignments",
        "include_proof_assignments",
        "include_scheduling_assignments",
        "in_review",
        "id",
        "is_overdue",
        "latest",
        "notes",
        "overdue",
        "pending",
        "priority",
        "proposal_id",
        "proposal_ids",
        "proposal_subject",
        "queue_summary",
        "requires_human_decision",
        "resolved",
        "resolved_at",
        "resolved_by_id",
        "routing_rule",
        "routing_rule_name",
        "sequence_id",
        "sequence_name",
        "status",
        "status_counts",
        "status_display",
        "updated_at",
    ),
    "command_center_control_plane": (
        "action",
        "action_key",
        "allowed_actions",
        "approval",
        "approval_checkpoints",
        "approval_id",
        "approvals",
        "budgets",
        "cost_budget_microunits",
        "decision",
        "decision_idempotency_key",
        "deferred",
        "deferred_at",
        "effect_budget",
        "effect_receipt_id",
        "expected_version",
        "expires_at",
        "id",
        "limit",
        "mandate",
        "mandate_id",
        "mandate_version",
        "mandates",
        "objective",
        "operation",
        "proposal_run_id",
        "reason",
        "rejection_reason_code",
        "replaces_approval_id",
        "resolution_run_id",
        "risk_ceiling",
        "status",
        "stop_conditions",
        "summary",
        "time_budget_seconds",
        "version",
    ),
    "organization_knowledge": (
        "action_receipt_id",
        "created_at",
        "decision",
        "item_ref",
        "operation",
        "outcome",
        "reason",
        "receipt",
        "receipt_id",
        "request_id",
        "status",
    ),
    "capacitor": (
        "active_accounts",
        "adjustment_payload",
        "anomaly_thresholds",
        "allocated_ce",
        "audit_events",
        "budget",
        "budgets",
        "capability_action",
        "carryover_ce",
        "carryover_mode",
        "completed_at",
        "configured_by",
        "count",
        "created",
        "created_at",
        "daily_ce_budget",
        "day",
        "decision_actor_id",
        "decision_at",
        "decision_note",
        "decision_state",
        "default_harness_key",
        "event_type",
        "event_type_counts",
        "harness_key",
        "id",
        "inbound_reserve_ce",
        "inbound_reserve_percent",
        "inbound_reserve_percent_effective",
        "local_date",
        "lane_id",
        "metadata",
        "operator_enabled",
        "preview_only",
        "override",
        "overrides",
        "payload",
        "positive_only",
        "priority_rank",
        "pto_ends_on",
        "pto_starts_on",
        "pto_strategy",
        "ramp_profile",
        "ramp_started_on",
        "recommendation_ids",
        "recommendations",
        "recommended_new_enrollments",
        "rep_email",
        "run_id",
        "run_local_date",
        "run_status",
        "run_statuses",
        "runs",
        "sequence",
        "sequence_id",
        "sequence_name",
        "started_at",
        "status",
        "supported_setting_groups",
        "status_counts",
        "target_active_accounts",
        "updated_at",
        # A-14 run-history facts: trigger is hoisted to the top level of each
        # run row and the per-run facts (people, sequences, receipt state,
        # external effects) ride beside it. Additive result keys; the
        # capacitor acceptance tests pin the result-side emission.
        "trigger",
        "people_count",
        "sequence_count",
        "receipt_state",
        "external_effects",
        # Run-history facts for History: per rep x sequence starts (exact-run
        # lookup only), the rep and held-rep counts, and the data date.
        "starts_by_rep_sequence",
        "sequence_names",
        "next_day_date",
        "next_day_by_rep",
        "rep_count",
        "held_rep_count",
        "data_as_of",
        "capacity_sync",
        "cutoff_local",
        "manual_pause",
        "new_lane_no_history",
        "overdue_count",
        "percent",
        "timezone",
        "utilization_percent",
        "volume_deviation_percent",
        "channel",
        "from",
        "to",
        "group",
        "rows",
        "best",
        "lowest",
        "plannable_per_rep",
        "reps_within_10pct",
        "team_avg",
        "window_days",
        "push_tracking_since",
    ),
    "churn": (
        "capability_action",
        "check_count",
        "contact_id",
        "created",
        "created_by",
        "current_company",
        "current_title",
        "detected_at",
        "event_type",
        "events",
        "id",
        "last_checked",
        "linkedin_id",
        "linkedin_url",
        "metrics",
        "monitored_profiles",
        "pending_churn_events",
        "profile",
        "profiles",
        "raw_profile_data",
        "status",
        "status_counts",
    ),
    "context_profiles": (
        "active_preferences",
        "applies_to_engines",
        "applies_to_surfaces",
        "batch_size",
        "capability_action",
        "category",
        "confidence_level",
        "confidence_score",
        "conflict_policy",
        "constraints",
        "context_pack",
        "contract_version",
        "description",
        "dimension_filters",
        "id",
        "include_inactive",
        "instructions",
        "is_active",
        "is_user_confirmed",
        "is_user_rejected",
        "knowledge_context",
        "learning_events",
        "metadata",
        "metrics",
        "min_edit_magnitude",
        "model_updates",
        "name",
        "organization_id",
        "preference_key",
        "preference_value",
        "preferences",
        "profile_type",
        "sample_count",
        "sequence_id",
        "slug",
        "source_count",
        "source_overrides",
        "source_rules",
        "sources",
        "surface",
        "unprocessed_content_edits",
        "updated_at",
        "user_id",
    ),
    "integrations": (
        "active_modes",
        "audit",
        "audit_event",
        "blocked",
        "blocked_reason",
        "capability",
        "action",
        "action_key",
        "actor",
        "capability_key",
        "capability_settings",
        "completed_at",
        "config",
        "configured",
        "configured_by_id",
        "contract_allows_write",
        "credential_ref_keys",
        "contract_status",
        "created",
        "created_at",
        "custom_vars",
        "data_movement_event_id",
        "derived_status",
        "direction",
        "dns_status",
        "domain",
        "dry_run",
        "enabled",
        "engine_key",
        "enrollment_id",
        "error_class",
        "error_message",
        "error_reason",
        "event_type",
        "external_event_id",
        "external_message_id",
        "external_recipient",
        "external_side_effect",
        "field_mapping_policy_decision_id",
        "from_email",
        "health",
        "id",
        "include_cutover_provider_settings",
        "include_mailgun_attribution_messages",
        "include_mailgun_dns_health_settings",
        "include_provider_settings_by_key",
        "integration_key",
        "last_checked_at",
        "lineage_ids",
        "mailgun_message_count",
        "mailgun_messages",
        "message_count",
        "message_id",
        "metric_id",
        "mode",
        "module_key",
        "missing_field_mapping_requirements",
        "missing_required_mappings",
        "mode_counts",
        "object_type",
        "planned",
        "policy_decision_id",
        "processed",
        "processed_at",
        "provider",
        "provider_count",
        "organization",
        "organization_id",
        "payload_preview",
        "projected_engine_key",
        "provider_key",
        "provider_keys",
        "provider_write_capability_key",
        "providers",
        "ready_provider_count",
        "ready_provider_keys",
        "recipient",
        "records_created",
        "records_failed",
        "records_processed",
        "records_updated",
        "request_path",
        "requested_mode",
        "resource_id",
        "resource_type",
        "route",
        "safe_preview",
        "send_created",
        "scope",
        "scope_key",
        "settings",
        "source",
        "started_at",
        "status",
        "step_id",
        "subject",
        "success",
        "summary",
        "surface_key",
        "target_key",
        "sync_log_count",
        "sync_logs",
        "sync_type",
        "tags",
        "to_email",
        "type",
        "webhook_event_count",
        "updated_at",
        "variant_id",
        "webhook_events",
        "write_safety_policy_decision_id",
    ),
    "lanes_refill": (
        # a Lane Contract candidate row as Candidate review reads it: the contact's own
        # name, the readiness score and tier, the rule flags, why the target holds it, and
        # why the lane picked it (``lanes.contract_why``)
        "company_unit_count",
        # batch D (PR-6): the active prospect exclusion that covers the row's person or
        # company (null when none), and how many known contacts a company exclusion would reach
        "exclusion",
        "known_contact_count",
        "first_name",
        "held_reasons",
        "last_name",
        "readiness_score",
        "tier",
        "verdict_reasons",
        "why_selected",
        "accepted_contact_count",
        "active_account_count",
        "active_enrollment_count",
        "already_running",
        "accepted",
        "accepted_candidates",
        "accepted_count",
        "assigned_reviewer_id",
        "assigned_reviewer_name",
        "assignment_id",
        "attention",
        "aggregates",
        "capability_action",
        "capacity_remaining",
        "candidate",
        "candidate_companies_considered",
        "candidate_limit",
        "candidate_id",
        "candidate_ids",
        "candidates",
        "companies_selected",
        "company_rejections",
        "completed_at",
        "contacts_per_account",
        "contacts_enrolled",
        "contacts_selected",
        "counts",
        "count",
        "created",
        "created_at",
        # CRM effect state on a candidate row, projected by
        # ``lanes.operator_service`` for the candidate and history reads and by
        # the candidate-review write. Undeclared, these six met
        # ``additionalProperties: False`` and refused every candidate carrying
        # effect state -- the Lanes review and history panels both 400'd.
        "crm_effect_authorization",
        "crm_effect_correlation_id",
        "crm_effect_error_code",
        "crm_effect_plan_hash",
        "crm_effect_plan_id",
        "crm_effect_status",
        "crm_owner_id",
        "cursor",
        "decision",
        "decisions",
        "enabled",
        "effect",
        # Spec 07 T-11: an owner-options row flags whether the person may send.
        # Undeclared, it met ``additionalProperties: False`` and refused the
        # whole owner-options read.
        "eligible",
        # An approval a request claimed and a worker is still writing (RES-1): the
        # candidate row's flag, and the bulk answer's count and rows.
        "effect_in_progress",
        "effect_in_progress_candidates",
        "effect_in_progress_count",
        "effect_receipt_refs",
        "effect_status",
        "effects",
        "error",
        "error_count",
        "errors",
        "gap",
        "has_more",
        "history",
        "hydrated_companies",
        "id",
        "lane_id",
        "lane_type",
        "lane",
        "lanes",
        "inventory",
        "latest_run",
        "latest_run_contacts_selected",
        "latest_run_gap",
        "latest_run_id",
        "latest_run_status",
        "materialized_ready_records",
        "materialized_total",
        "max_unit_count",
        "metrics",
        "min_unit_count",
        "next_action",
        "next_cursor",
        "not_due",
        "operation",
        "owner_email",
        "owner_hubspot_id",
        "owner_name",
        "owner_options",
        "owner_role",
        "paused",
        "payload",
        "pending_review_contact_count",
        "preflight",
        "read_only",
        "policy_enabled",
        "policy_contract_key",
        "policy_plan",
        "policy_schema_version",
        "policy_target_active_accounts",
        "priority_rank",
        "reason_code",
        "reason",
        "recommendation_ids",
        "recommended_new_enrollments",
        "rejected_contact_count",
        "rejected_candidates",
        "rejected_count",
        "rejection_reason",
        "rep_email",
        "retired",
        "retired_at",
        "review_mode",
        "reviewer_assignments",
        "reviewer_email",
        "reviewer_id",
        "workspace_id",
        "workstream_id",
        "filter_catalog_id",
        "filter_catalog_version",
        "filter_catalog_digest",
        "source_constraints",
        "run",
        "run_id",
        "runs",
        "sample_count",
        "samples",
        "search",
        "sequence_id",
        "sequence_name",
        "sequence_priority_rank",
        "sequence_status",
        "sort",
        "sort_order",
        "source",
        "source_freshness",
        "source_identity",
        "source_company_id",
        "supply_health",
        "state",
        "state_tone",
        "status",
        "target_active_accounts",
        "capability_receipt_id",
        "refill_run_id",
        "shortfall",
        "replayed",
        "enrolled_total",
        "requested_count",
        "results",
        "active_accounts",
        "active_accounts_before",
        "pending_review_accounts",
        "selected_companies",
        "selected_contacts",
        "contact_rejections",
        "final_quality_rejections",
        "started_at",
        "research_campaign_id",
        "research_run_id",
        "research_authority_ref",
        "email",
        "full_name",
        "job_title",
        "company_name",
        "company_domain",
        "contact_score",
        "priority_level",
        "assigned_rep_email",
        "reviewed_by_id",
        "reviewed_at",
        "enrollment_id",
        "queue_position",
        "decision_receipt",
        "decision_receipts",
        "decided_by_id",
        "outcome_status",
        "refill_run_id",
        "replayed",
        "kind",
        "occurred_at",
        "safety_mode",
        "terminal_reason",
        "stage",
        "allowed",
        "execution_status",
        "subject_type",
        "subject_id",
        "updated_at",
        "updated_fields",
        # the refill preview: its reserve/new split, per-sample source, the CRM step it
        # cannot see, the gates a forced run skips, and whether the run would refuse
        "contacts",
        "cooldown_until",
        "crm_checks_at_run",
        "from_reserve",
        "from_reserve_accounts",
        "from_reserve_contacts",
        "new_accounts",
        "reserve_accounts",
        "will_refuse",
        "window_opens",
    ),
    "renewals": (
        "deleted",
        "entity",
        "id",
        "name",
        "record_id",
        "renewal_contract",
        "results",
        "status",
        "usage_operation",
        "values",
    ),
    "research_tables": (
        "account_label",
        "open_total",
        "refused",
        "requested",
        "started",
        "where_to_see",
        "account_output_id",
        "account_output_status_counts",
        "account_outputs",
        "blocked_campaigns",
        "blocked_candidates",
        "blocked_reason",
        "blocked_records",
        "blocking_reasons",
        "campaign_count",
        "campaign_id",
        "campaign_ids",
        "campaign_kind_counts",
        "campaign_label",
        "campaign_name",
        "campaign_status_counts",
        "campaigns",
        "campaigns_sampled",
        "candidate_decision_counts",
        "candidate_id",
        "candidate_ids",
        "candidates",
        "candidates_sampled",
        "capability",
        "capability_action",
        "company_name",
        "component_id",
        "completed_at",
        "completed_campaigns",
        "configuration",
        "configuration_digest",
        "configuration_key",
        "confidence",
        "contact_deliverability_counts",
        "contact_label",
        "contact_output_id",
        "contact_outputs",
        "counts",
        "created",
        "created_at",
        "created_by",
        "created_candidates",
        "credential_ref_keys",
        "credential_refs",
        "data_movement_event",
        "data_movement_events",
        "data_movement_ids",
        "defaults",
        "delivery_readback_ids",
        "delivery_readbacks",
        "delivery_status_counts",
        "description",
        "domain",
        "duplicate_candidates",
        "engine_run_id",
        "error",
        # The research operational summary's readiness block counts execution
        # configurations (research_tables/capabilities.py
        # ResearchOperationalSummaryReadHandler). The inventory missed this
        # nested name when it caught ``latest_execution_configurations``, so
        # the closed readiness object rejected its OWN producer's payload with
        # "$.readiness: does not satisfy anyOf" on every call. Declaring the
        # emitted name closes the gap without changing any runtime payload.
        "execution_configurations",
        "external_id",
        "failed_campaigns",
        "field_lineage",
        "field_lineage_records",
        "field_name",
        "id",
        "ids",
        "kind",
        "label",
        "lane_filter_values",
        "latest_campaigns",
        "latest_delivery_readbacks",
        "latest_field_lineage",
        "latest_readiness_records",
        "latest_size",
        "latest_execution_configurations",
        "lineage_ids",
        "meter_key",
        "mode",
        "model",
        "model_usage_events",
        "name",
        "object_type",
        "operation",
        "owner_source",
        "provider_key",
        "pricing_version",
        "quantity",
        "readiness",
        "readiness_ids",
        "readiness_records",
        "readiness_status_counts",
        "ready_at",
        "ready_records",
        "records",
        "review_records",
        "route",
        "rule_results",
        "running_campaigns",
        "safe_preview",
        "safety_policy",
        "sample_size",
        "source",
        "source_config",
        "stage_kind_counts",
        "stage_status_counts",
        "stages",
        "started_at",
        "status",
        "status_counts",
        "suppressed_candidates",
        "target",
        "task_class",
        "trace_ref",
        "updated_at",
        "updated_fields",
        "usage_event_ids",
        "value",
        "window",
        "workspace_id",
        "workstream_id",
        "revision",
    ),
    "sequence_builder": (
        "active_accounts_before",
        "applied",
        "already_running",
        "approval_mode",
        "assigned_rep_email",
        "assigned_rep_role",
        "attempts",
        "bucket_account_key",
        "candidate_id",
        "capacity_decision",
        "capacity_decision_id",
        "capacity_reason_code",
        "channel",
        "companies_selected",
        "company_name",
        "completed_at",
        "confidence_score",
        "contact_id",
        "contacts_enrolled",
        "contacts_selected",
        "content_proposal_statuses",
        "contract_version",
        "count",
        "created_at",
        "current_step_id",
        "description",
        "email",
        "enabled",
        "enrolled_at",
        "enrollment",
        "enrollment_id",
        "enrollments",
        "errors",
        "exit_reason",
        "force",
        "gap",
        "hubspot_contact_id",
        "id",
        "ids",
        "lane_id",
        "lane_owner_email",
        "last_action_at",
        "lead_list_runs",
        "lead_list_workflow_status",
        "legacy_contact_id",
        "max_ready_records",
        "name",
        "not_due",
        "number_of_enriched_companies",
        "number_of_enriched_contacts",
        "owner_email",
        "owner_id",
        "ordered_step_ids",
        "position",
        "proposals",
        "proposed_subject",
        "readiness_candidates",
        "readiness_lanes",
        "readiness_policies",
        "readiness_runs",
        "ready_records",
        "reason",
        "research_status",
        "run",
        "salesforce_contact_id",
        "salesforce_lead_id",
        "sequence",
        "sequence_id",
        "sequence_name",
        "sequence_type",
        "sequences",
        "stage",
        "started_at",
        "status",
        "status_counts",
        "step_count",
        "step_id",
        "step",
        "step_number",
        "step_type",
        "steps",
        "target_active_accounts",
        "target_step_id",
        "updated_at",
        "updated_fields",
        "updated_step_id",
    ),
    "workspace_collaboration": (
        "action",
        "activity",
        "archived_at",
        "aria_run_id",
        "artifact_id",
        "artifact_kind",
        "artifact_version_id",
        "artifacts",
        "content_hash",
        "created_at",
        "current_version",
        "completed_at",
        "description",
        "details",
        "event_type",
        "expected_revision",
        "expires_at",
        "extensions",
        "idempotency_key",
        "is_active",
        "history",
        "latest_version",
        "limit",
        "limits",
        "membership",
        "membership_id",
        "name",
        "objective",
        "operation",
        "payload",
        "receipt",
        "receipt_id",
        "request_id",
        "results",
        "retention_days",
        "revision",
        "role",
        "schema",
        "slug",
        "status",
        "target_id",
        "target_type",
        "thread_binding_id",
        "thread_id",
        "title",
        "updated_at",
        "user_id",
        "version",
        "versions",
        "workspace",
        "workspace_id",
        "workstream",
        "workstream_id",
        "workstreams",
    ),
}


_SCALAR_SCHEMA: dict[str, Any] = {
    "anyOf": [
        {"type": "null"},
        {"type": "boolean"},
        {"type": "integer"},
        {"type": "number"},
        {"type": "string"},
    ]
}

FILTER_CONSTRAINT_MAX_COUNT = 25
FILTER_CONSTRAINT_MAX_SERIALIZED_BYTES = 16_384
FILTER_CONSTRAINT_MAX_SOURCE_KEY_LENGTH = 128
FILTER_CONSTRAINT_MAX_OPERATOR_LENGTH = 32
FILTER_CONSTRAINT_MAX_LIST_VALUES = 50
FILTER_CONSTRAINT_MAX_STRING_LENGTH = 512


def _filter_constraint_schema(*, resolved: bool) -> dict[str, Any]:
    bounded_scalar = {
        "anyOf": [
            {"type": "boolean"},
            {"type": "integer"},
            {"type": "number"},
            {"type": "string", "maxLength": FILTER_CONSTRAINT_MAX_STRING_LENGTH},
        ]
    }
    properties: dict[str, Any] = {
        "source_key": {
            "type": "string",
            "minLength": 1,
            "maxLength": FILTER_CONSTRAINT_MAX_SOURCE_KEY_LENGTH,
        },
        "operator": {
            "type": "string",
            "minLength": 1,
            "maxLength": FILTER_CONSTRAINT_MAX_OPERATOR_LENGTH,
        },
        "value": {
            "anyOf": [
                *bounded_scalar["anyOf"],
                {
                    "type": "array",
                    "maxItems": FILTER_CONSTRAINT_MAX_LIST_VALUES,
                    "items": bounded_scalar,
                },
            ]
        },
    }
    required = ["source_key", "operator", "value"]
    if resolved:
        properties["value_type"] = {"type": "string", "maxLength": 32}
        required.append("value_type")
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _scalar_or_array_schema() -> dict[str, Any]:
    return {
        "anyOf": [
            *_SCALAR_SCHEMA["anyOf"],
            {"type": "array", "items": dict(_SCALAR_SCHEMA)},
        ]
    }


def _bounded_json_map_schema(depth: int = 3) -> dict[str, Any]:
    """Allow dynamic JSON keys while keeping their values finitely bounded."""

    scalar_or_array = _scalar_or_array_schema()
    if depth <= 0:
        return {
            "type": "object",
            "additionalProperties": scalar_or_array,
        }
    child_map = _bounded_json_map_schema(depth - 1)
    child_value = {
        "anyOf": [
            *_SCALAR_SCHEMA["anyOf"],
            child_map,
            {
                "type": "array",
                "items": {
                    "anyOf": [*_SCALAR_SCHEMA["anyOf"], child_map],
                },
            },
        ]
    }
    return {
        "type": "object",
        "additionalProperties": child_value,
    }


def _nullable_closed_object(
    properties: Mapping[str, Any],
    *,
    required: tuple[str, ...] = (),
) -> dict[str, Any]:
    object_schema: dict[str, Any] = {
        "type": "object",
        "properties": dict(properties),
        "additionalProperties": False,
    }
    if required:
        object_schema["required"] = list(required)
    return {"anyOf": [{"type": "null"}, object_schema]}


def _research_citation_schema() -> dict[str, Any]:
    scalar = _scalar_or_array_schema()
    return {
        "type": "object",
        "properties": {
            field: scalar
            for field in (
                "artifact_id",
                "authority_ref",
                "campaign_id",
                "engine_run_id",
                "evidence_id",
                "freshness",
                "observed_at",
                "receipt_id",
                "source_label",
                "source_locator",
                "span_hash",
                "valid_until",
            )
        },
        "additionalProperties": False,
    }


def _research_cited_answer_schema() -> dict[str, Any]:
    scalar = _scalar_or_array_schema()
    artifact_row = {
        "type": "object",
        "properties": {
            "artifact_id": scalar,
            "authority_ref": scalar,
            "content": _bounded_json_map_schema(depth=4),
            "created_at": scalar,
            "kind": scalar,
            "label": scalar,
            "updated_at": scalar,
            "version": scalar,
        },
        "additionalProperties": False,
    }
    fact = {
        "type": "object",
        "properties": {
            "authority_ref": scalar,
            "citation_ids": scalar,
            "fact_revision_id": scalar,
            "field_key": scalar,
            "revision": scalar,
            "subject_id": scalar,
            "subject_type": scalar,
            "unit": scalar,
            "valid_from": scalar,
            "valid_until": scalar,
            "value": {
                "anyOf": [
                    *_SCALAR_SCHEMA["anyOf"],
                    _bounded_json_map_schema(depth=4),
                    {
                        "type": "array",
                        "items": {
                            "anyOf": [
                                *_SCALAR_SCHEMA["anyOf"],
                                _bounded_json_map_schema(depth=3),
                            ]
                        },
                    },
                ]
            },
        },
        "additionalProperties": False,
    }
    verdict = _nullable_closed_object(
        {
            "authority_ref": scalar,
            "disposition": scalar,
            "evaluated_at": scalar,
            "fact_revision_ids": scalar,
            "reason_codes": scalar,
            "revision": scalar,
            "ruleset": {
                "type": "object",
                "properties": {"id": scalar, "version": scalar},
                "additionalProperties": False,
            },
            "subject_id": scalar,
            "subject_type": scalar,
            "valid_until": scalar,
            "verdict_id": scalar,
        }
    )
    return {
        "type": "object",
        "properties": {
            "answer_kind": scalar,
            "artifacts": {"type": "array", "items": artifact_row},
            "as_of": scalar,
            "campaign": _nullable_closed_object(
                {
                    "campaign_id": scalar,
                    "kind": scalar,
                    "label": scalar,
                    "status": scalar,
                }
            ),
            "campaign_id": scalar,
            "compile_state": scalar,
            "current_stage": scalar,
            "engine_run_id": scalar,
            "facts": {"type": "array", "items": fact},
            "question": scalar,
            "reason_codes": scalar,
            "schema_version": scalar,
            "scope": _nullable_closed_object(
                {
                    "workspace_id": scalar,
                    "workstream_id": scalar,
                }
            ),
            "status": scalar,
            "terminal": scalar,
            "terminal_reason": scalar,
            "verdict": verdict,
            "workspace": _nullable_closed_object(
                {"name": scalar, "workspace_id": scalar}
            ),
        },
        "additionalProperties": False,
    }


def _research_promotion_proposal_schema() -> dict[str, Any]:
    scalar = _scalar_or_array_schema()
    return {
        "type": "object",
        "properties": {
            "activates_target": scalar,
            "citations": {
                "type": "array",
                "items": _research_citation_schema(),
            },
            "cited_answer": _research_cited_answer_schema(),
            "rationale": scalar,
            "schema_version": scalar,
            "status": scalar,
            "subject_id": scalar,
            "subject_type": scalar,
            "target": scalar,
        },
        "additionalProperties": False,
    }


def _sequence_performance_rates_schema() -> dict[str, Any]:
    """Closed result schema for the already-computed sequence delivery rates.

    The rates come from ``sequences/services/sequence_detail_truth.py``: the
    organization aggregate carries a rate only when the window has delivered
    mail (``None`` otherwise), and each per-sequence row divides by sent mail.
    Rate rows are deliberately typed here rather than through
    ``MODULE_FIELDS["analytics"]``: the generic bounded-value builder would
    reject every rate key it does not already know, and widening that shared
    inventory would relax nested properties on the module's existing actions.
    """

    rate_row = {
        "type": "object",
        "properties": {
            "sequence_id": {"type": "string"},
            "sequence_name": {"type": "string"},
            "total_sent": {"type": "integer", "minimum": 0},
            "total_delivered": {"type": "integer", "minimum": 0},
            "total_opened": {"type": "integer", "minimum": 0},
            "total_clicked": {"type": "integer", "minimum": 0},
            "total_replied": {"type": "integer", "minimum": 0},
            "open_rate": {"type": "number"},
            "click_rate": {"type": "number"},
            "reply_rate": {"type": "number"},
        },
        "required": [
            "sequence_id",
            "sequence_name",
            "total_sent",
            "total_delivered",
            "total_opened",
            "total_clicked",
            "total_replied",
            "open_rate",
            "click_rate",
            "reply_rate",
        ],
        "additionalProperties": False,
    }
    nullable_number = {"anyOf": [{"type": "number"}, {"type": "null"}]}
    return {
        "type": "object",
        "properties": {
            "scope": {"type": "string", "enum": ["organization", "sequence"]},
            "as_of": {"type": "string"},
            "window": {
                "type": "object",
                "properties": {
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                },
                "required": ["start", "end"],
                "additionalProperties": False,
            },
            "metrics": {
                "type": "object",
                "properties": {
                    "sent": {"type": "integer", "minimum": 0},
                    "delivered": {"type": "integer", "minimum": 0},
                    "opened": {"type": "integer", "minimum": 0},
                    "replied": {"type": "integer", "minimum": 0},
                    "open_rate": nullable_number,
                    "reply_rate": nullable_number,
                },
                "required": [
                    "sent",
                    "delivered",
                    "opened",
                    "replied",
                    "open_rate",
                    "reply_rate",
                ],
                "additionalProperties": False,
            },
            "rates": {
                "type": "array",
                "maxItems": 100,
                "items": rate_row,
            },
        },
        "required": ["scope", "as_of", "window", "metrics", "rates"],
        "additionalProperties": False,
    }


_CAPACITY_MAP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": {
        "anyOf": [
            {"type": "integer", "minimum": 0},
            {"type": "boolean"},
        ]
    },
}

_NUMERIC_MAP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": {"type": "integer", "minimum": 0},
}

_SCALAR_MAP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": _scalar_or_array_schema(),
}

#: One operator-declared pilot success criterion. The comparison itself is
#: evaluated deterministically by ``command_center.agentic_policy``; the closed
#: operator vocabulary lives there, so this catalog declares the structure and
#: the policy stays the single authority for what the structure may say.
_PILOT_SUCCESS_CRITERION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "metric": {
            "type": "string",
            "minLength": 1,
            "maxLength": 120,
            "description": "The measured quantity this criterion tests.",
        },
        "op": {
            "type": "string",
            "minLength": 1,
            "maxLength": 16,
            "description": "A comparison operator the pilot policy accepts.",
        },
        "threshold": {
            "type": "number",
            "description": "The finite number the measurement is compared against.",
        },
    },
    "required": ["metric", "op", "threshold"],
    "additionalProperties": False,
}

_PILOT_SUCCESS_CRITERIA_SCHEMA: dict[str, Any] = {
    "type": "array",
    "description": (
        "The goal as structured criteria, declared by the authenticated operator "
        "at evaluation time."
    ),
    "items": _PILOT_SUCCESS_CRITERION_SCHEMA,
}

#: Operator-named measurements. The keys cannot be enumerated ahead of time, so
#: every key is admitted while every value stays a number; the policy refuses a
#: measurement that is not finite.
_PILOT_OBSERVATIONS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "The measured values, keyed by the metric each criterion names.",
    "additionalProperties": {"type": "number"},
}

#: One budget line as ``serialize_mandate_version`` emits it: the configured
#: limit and the units already reserved or committed against it.
_PILOT_MANDATE_BUDGET_LINE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "limit": {"type": "integer", "minimum": 0},
        "used": {"type": "integer", "minimum": 0},
    },
    "required": ["limit", "used"],
    "additionalProperties": False,
}

#: The exact closed shape one serialized pilot mandate version publishes. Both
#: scoped pilot actions return this object (write: ``mandate``; read:
#: ``mandates``), and it is declared here rather than inferred from the module
#: field bag: the bag is a permissive union that never carried
#: ``terminal_reason``, so a real readback failed its own result contract.
_PILOT_MANDATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "version": {"type": "integer", "minimum": 1},
        "status": {"type": "string"},
        "terminal_reason": {"type": "string"},
        "objective": {"type": "string"},
        "allowed_actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "minLength": 1},
                    "version": {"type": "integer", "minimum": 1},
                },
                "required": ["key", "version"],
                "additionalProperties": False,
            },
        },
        "risk_ceiling": {"type": "integer", "minimum": 0},
        "expires_at": {"type": "string", "minLength": 1},
        "budgets": {
            "type": "object",
            "properties": {
                "time": deepcopy(_PILOT_MANDATE_BUDGET_LINE_SCHEMA),
                "cost": deepcopy(_PILOT_MANDATE_BUDGET_LINE_SCHEMA),
                "effect": deepcopy(_PILOT_MANDATE_BUDGET_LINE_SCHEMA),
            },
            "required": ["time", "cost", "effect"],
            "additionalProperties": False,
        },
    },
    "required": [
        "id",
        "version",
        "status",
        "terminal_reason",
        "objective",
        "allowed_actions",
        "risk_ceiling",
        "expires_at",
        "budgets",
    ],
    "additionalProperties": False,
}

_NUMERIC_MAP_OR_SCALAR_FIELDS = {"quota_requested"}
_SCALAR_MAP_FIELDS = {
    "aggregates",
    "metrics",
    "status_counts",
    "sequence_names",
    "event_type_counts",
    "mode_counts",
    "campaign_status_counts",
    "campaign_kind_counts",
    "stage_status_counts",
    "stage_kind_counts",
    "candidate_decision_counts",
    "readiness_status_counts",
    "account_output_status_counts",
    "contact_deliverability_counts",
    "delivery_status_counts",
    "content_proposal_statuses",
    "company_rejections",
    "contact_rejections",
    "final_quality_rejections",
}
_JSON_MAP_FIELDS = {
    "adjustment_payload",
    "starts_by_rep_sequence",
    "next_day_by_rep",
    "analysis_data",
    "audit",
    "approved_plan",
    "research_criteria",
    "capability_settings",
    "config",
    "credential_refs",
    "custom_vars",
    "constraints",
    # The Context Profile knowledge lens and its resolved knowledge-context
    # binding: ContextProfile.to_context_pack_source() and
    # compile_agent_context_pack emit these maps inside every context-pack
    # source, so the closed result schema must declare them.
    "conflict_policy",
    "dimension_filters",
    "knowledge_context",
    "source_rules",
    "counts",
    # A ``crm_effect_reauthorization.v1`` receipt copied verbatim from the
    # candidate row, so its keys are the receipt's, not a fixed inventory.
    "crm_effect_authorization",
    "defaults",
    "dns_status",
    "health",
    "metadata",
    "outbound_home",
    "payload",
    "payload_preview",
    "policy_plan",
    "raw_profile_data",
    "rule_results",
    "lane_filter_values",
    "safe_preview",
    "safety_policy",
    "settings",
    "source_config",
    "source_overrides",
    "summary",
    "values",
    "voice_policy",
    "budgets",
    "extensions",
    "limits",
    "effect_receipt_refs",
    "filter_binding",
    "filter_dimensions",
}

#: A Research ``source_config`` holds the organization's own company-type packs:
#: ``company_type_packs.<pack>.signals.<kind>`` is a list of signal objects
#: (``{id, where, weight, pattern}``), five object levels deep counting
#: ``source_config``. The default bound (3) admits four, so a valid org config
#: failed its own read and write. Depth 4 admits exactly the pack format.
_SOURCE_CONFIG_MAP_DEPTH = 4

_JSON_MAP_OR_SCALAR_FIELDS = {"error", "output", "preference_value"}
_OBJECT_ARRAY_FIELDS = {
    "latest",
    "ramp_profile",
    "reviewer_assignments",
    "samples",
    "sources",
}
_PROVIDER_SETTING_FIELDS = (
    "configured",
    "id",
    "provider_key",
    "scope",
    "scope_key",
    "projected_engine_key",
    "organization_id",
    "enabled",
    "mode",
    "credential_ref_keys",
    "capability_settings",
    "health",
    "configured_by_id",
    "last_checked_at",
)


def _explicit_map_schema(field: str) -> dict[str, Any] | None:
    if field == "capacity_sync":
        return {
            "type": "object",
            "properties": {
                "cutoff_local": {
                    "type": "string",
                    "pattern": r"^(?:[01]\d|2[0-3]):[0-5]\d$",
                },
                "timezone": {
                    "type": "string",
                    "minLength": 3,
                    "maxLength": 64,
                    "pattern": r"^(?:UTC|[A-Za-z_+-]+(?:/[A-Za-z0-9._+-]+)+)$",
                },
            },
            "required": ["cutoff_local", "timezone"],
            "additionalProperties": False,
        }
    if field == "anomaly_thresholds":
        return {
            "type": "object",
            "properties": {
                "overdue_count": {"type": "integer", "minimum": 0},
                "volume_deviation_percent": {"type": "integer", "minimum": 0},
                "utilization_percent": {"type": "integer", "minimum": 0},
                "manual_pause": {"type": "boolean"},
                "new_lane_no_history": {"type": "boolean"},
            },
            "additionalProperties": False,
        }
    if field == "correlation":
        return {
            "type": "object",
            "properties": {
                key: {"type": "string"}
                for key in (
                    "ingress_key",
                    "request_id",
                    "conversation_id",
                    "sequence_id",
                    "content_id",
                    "external_id",
                )
            },
            "additionalProperties": False,
        }
    if field == "draft_assignment_id":
        # Lane PC2 (D55). Aria's rule for an approval draft lives HERE, in the
        # tool's own schema, not in a server gate on model text.
        return {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "description": (
                "The id of one approval whose full draft you need. On that "
                "approval's page, answer from the page facts when they show the "
                "whole draft: the approval is available and neither the body nor "
                "the subject is marked truncated. Otherwise (the approval is not "
                "on screen, the page facts are cut, or they are unavailable) pass "
                "its id here. approval_draft then holds the subject, the body up to "
                "8000 characters with its line breaks, body_truncated, the "
                "recipient name and the step label: the text the approval page "
                "shows. If this read is refused or not available, say that you "
                "cannot read that draft; do not describe the step's template or "
                "instructions as if they were the draft."
            ),
        }
    if field == "approval_draft":
        flag = {"type": "boolean"}
        return {
            "type": "object",
            "properties": {
                "approval_id": {"type": "string", "maxLength": 64},
                "status": {"type": "string", "maxLength": 64},
                "channel": {"type": "string", "maxLength": 64},
                "step_label": {"type": "string", "maxLength": 400},
                "recipient_name": {"type": "string", "maxLength": 400},
                "text_source": {
                    "type": "string",
                    "enum": ["resolved_preview", "stored_template"],
                },
                "preview_unavailable_reason": {"type": "string", "maxLength": 128},
                "subject": {"type": "string", "maxLength": 1000},
                "subject_truncated": flag,
                "body": {"type": "string", "maxLength": 8000},
                "body_truncated": flag,
                "body_length": {"type": "integer", "minimum": 0},
            },
            "required": [
                "approval_id",
                "status",
                "channel",
                "step_label",
                "recipient_name",
                "text_source",
                "preview_unavailable_reason",
                "subject",
                "subject_truncated",
                "body",
                "body_truncated",
                "body_length",
            ],
            "additionalProperties": False,
        }
    if field == "catalog_version":
        return {"type": "integer", "minimum": 1}
    if field == "filter_catalog_binding":
        return _bounded_json_map_schema(depth=3)
    if field == "supply_health":
        nullable_string = {
            "anyOf": [
                {"type": "null"},
                {"type": "string"},
            ]
        }
        return {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string"},
                        "policy_fingerprint": {"type": "string"},
                        "source_as_of": nullable_string,
                        "evaluated_at": {"type": "string"},
                        "next_evaluation_at": {"type": "string"},
                        "active_account_count": {"type": "integer"},
                        "pending_account_count": {"type": "integer"},
                        "eligible_account_count": {"type": "integer"},
                        "eligible_contact_count": {"type": "integer"},
                        "duplicate_contact_count": {"type": "integer"},
                        "duplicate_account_count": {"type": "integer"},
                        "deficit_account_count": {"type": "integer"},
                        "top_blocker": {"type": "string"},
                        "recovery_state": {"type": "string"},
                        "alert_id": {"type": "string"},
                        "shortage_request_id": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            ]
        }
    if field in {"source_constraints", "resolved_constraints"}:
        return {
            "type": "array",
            "maxItems": FILTER_CONSTRAINT_MAX_COUNT,
            "items": _filter_constraint_schema(
                resolved=field == "resolved_constraints"
            ),
        }
    if field == "dimensions":
        return {
            "type": "array",
            "maxItems": FILTER_CONSTRAINT_MAX_COUNT,
            "items": {
                "type": "object",
                "properties": {
                    "source_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": FILTER_CONSTRAINT_MAX_SOURCE_KEY_LENGTH,
                    }
                },
                "required": ["source_key"],
                "additionalProperties": False,
            },
        }
    if field in {"catalog", "remediation"}:
        return {
            "anyOf": [
                {"type": "null"},
                _bounded_json_map_schema(depth=3),
            ]
        }
    if field == "errors":
        return {
            "type": "array",
            "items": {
                "anyOf": [
                    *_SCALAR_SCHEMA["anyOf"],
                    _bounded_json_map_schema(depth=3),
                ]
            },
        }
    if field == "artifact":
        return _research_cited_answer_schema()
    if field == "citations":
        return {
            "type": "array",
            "items": _research_citation_schema(),
        }
    if field == "proposal":
        return _research_promotion_proposal_schema()
    if field == "runtime_authorities":
        return {
            "type": "array",
            "items": _bounded_json_map_schema(depth=4),
        }
    if field == "steps":
        return {
            "type": "array",
            "items": _bounded_json_map_schema(depth=4),
        }
    if field == "exclusion":
        # a candidate row's active prospect exclusion: null, or the scope and key that match
        return {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "properties": {
                        "scope": {"type": "string", "enum": ["contact", "company"]},
                        "matched_on": {"type": "string", "maxLength": 32},
                        "key": {"type": "string", "maxLength": 320},
                    },
                    "required": ["scope"],
                    "additionalProperties": False,
                },
            ]
        }
    if field in {"held_reasons", "verdict_reasons"}:
        # a candidate row's reasons: code, label and (held) the value the guard saw
        return {
            "type": "array",
            "maxItems": 50,
            "items": _bounded_json_map_schema(depth=1),
        }
    if field == "why_selected":
        # the run that picked the row, the rules and readiness checks it met, the CRM
        # guard readings at selection: maps and lists of maps, never deeper
        return _bounded_json_map_schema(depth=3)
    if field == "budgets":
        budget_map = _bounded_json_map_schema()
        return {
            "anyOf": [
                budget_map,
                {
                    "type": "array",
                    "items": budget_map,
                },
            ]
        }
    if field == "capacity_requested":
        return dict(_CAPACITY_MAP_SCHEMA)
    if field in _NUMERIC_MAP_OR_SCALAR_FIELDS:
        return {
            "anyOf": [
                *_SCALAR_SCHEMA["anyOf"],
                dict(_NUMERIC_MAP_SCHEMA),
            ]
        }
    if field in _SCALAR_MAP_FIELDS:
        return dict(_SCALAR_MAP_SCHEMA)
    if field == "provider_settings_by_key":
        scalar_or_array = _scalar_or_array_schema()
        provider_schema = {
            "type": "object",
            "properties": {
                provider_field: (
                    _bounded_json_map_schema()
                    if provider_field in {"capability_settings", "health"}
                    else scalar_or_array
                )
                for provider_field in _PROVIDER_SETTING_FIELDS
            },
            "additionalProperties": False,
        }
        return {
            "type": "object",
            "additionalProperties": provider_schema,
        }
    if field == "source_config":
        return _bounded_json_map_schema(_SOURCE_CONFIG_MAP_DEPTH)
    if field in _JSON_MAP_FIELDS:
        return _bounded_json_map_schema()
    if field in _JSON_MAP_OR_SCALAR_FIELDS:
        return {
            "anyOf": [
                *_SCALAR_SCHEMA["anyOf"],
                _bounded_json_map_schema(),
            ]
        }
    if field == "rejection_reason_code":
        # The closed taxonomy is ``PILOT_REJECTION_REASON_CODES`` in the policy
        # module; this leaf catalog declares the type only, so the vocabulary
        # stays in exactly one place.
        return {
            "type": "string",
            "description": (
                "Optional machine-readable rejection reason; valid only with "
                "decision=reject."
            ),
        }
    return None


def _bounded_value_schema(fields: tuple[str, ...]) -> dict[str, Any]:
    scalar_or_array = _scalar_or_array_schema()
    leaf_object = {
        "type": "object",
        "properties": {
            field: _explicit_map_schema(field) or scalar_or_array for field in fields
        },
        "additionalProperties": False,
    }
    nested_properties = {
        field: (
            _explicit_map_schema(field)
            or (
                {"type": "array", "items": leaf_object}
                if field in _OBJECT_ARRAY_FIELDS
                else scalar_or_array
            )
        )
        for field in fields
    }
    bounded_object = {
        "type": "object",
        "properties": nested_properties,
        "additionalProperties": False,
    }
    return {
        "anyOf": [
            *_SCALAR_SCHEMA["anyOf"],
            bounded_object,
            {
                "type": "array",
                "items": {
                    "anyOf": [*_SCALAR_SCHEMA["anyOf"], bounded_object],
                },
            },
        ]
    }


def closed_action_object_schema(module_key: str) -> dict[str, Any]:
    """Return the explicit bounded request/result object schema for a module."""

    fields = tuple(dict.fromkeys((*COMMON_REQUEST_FIELDS, *MODULE_FIELDS[module_key])))
    value_schema = _bounded_value_schema(fields)
    return {
        "type": "object",
        "properties": {field: value_schema for field in fields},
        "additionalProperties": False,
    }


ERROR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["code", "message"],
    "properties": {
        "code": {"type": "string"},
        "message": {"type": "string"},
        "details": {
            "type": "object",
            "properties": {
                "action_key": {"type": "string"},
                "action_version": {"type": "integer"},
                "denial_stage": {"type": "string"},
                "reason_code": {"type": "string"},
                "receipt_id": {"type": "string"},
                "request_hash": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    "additionalProperties": False,
}


def _action_object_schema(
    module_key: str,
    fields: tuple[str, ...],
    *,
    required: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Build one closed top-level action schema from an explicit field inventory."""

    unknown_required = set(required) - set(fields)
    if unknown_required:
        raise ValueError(
            f"{module_key} action schema requires undeclared fields: "
            f"{sorted(unknown_required)}"
        )
    nested_fields = tuple(dict.fromkeys((*fields, *MODULE_FIELDS[module_key])))
    value_schema = _bounded_value_schema(nested_fields)
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            field: _explicit_map_schema(field) or value_schema for field in fields
        },
        "additionalProperties": False,
    }
    if required:
        schema["required"] = list(required)
    return schema


def _io(
    request: tuple[str, ...],
    result: tuple[str, ...],
    *,
    request_required: tuple[str, ...] = (),
    result_required: tuple[str, ...] = (),
) -> dict[str, tuple[str, ...]]:
    return {
        "request": request,
        "result": result,
        "request_required": request_required,
        "result_required": result_required,
    }


_APPROVAL_READ_IO = _io(
    (
        "assignment_ids",
        "engine_key",
        "include_control_plane_assignments",
        "include_proof_assignments",
        "include_scheduling_assignments",
        "limit",
        "proposal_ids",
    ),
    (
        "assignments",
        "status_counts",
        "overdue",
        "queue_summary",
        "scheduling_assignments",
        "control_plane_assignments",
        "proof_assignments",
    ),
    result_required=("assignments", "status_counts", "overdue", "queue_summary"),
)
_APPROVAL_WRITE_IO = _io(
    (
        "operation",
        "approval_assignment_id",
        "content_proposal_id",
        "assigned_approver_id",
        "notes",
        "engine_key",
        "budget_key",
        "capacity_requested",
        "_capability_capacity_decision_id",
        "_capability_capacity_decision",
        "_capability_capacity_reason_code",
    ),
    (
        "operation",
        "assignment",
        "engine_run_id",
        "actor_user_id",
        "content_proposal_id",
        "assigned_approver_id",
        "capacity_decision_id",
        "capacity_decision",
        "capacity_reason_code",
    ),
    request_required=("operation",),
    result_required=("operation",),
)


# This is deliberately action keyed. These fields come from the registered
# handlers' payload reads and returned mappings; they are not module-wide bags.
ACTION_IO_DECLARATIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "ai_video.video_generation_requests.read": _io(
        (
            "operation",
            "request_id",
            "status",
            "client",
            "rep",
            "template",
            "contact",
            "sequence",
            "sequence_step",
            "search",
            "ordering",
            "page",
            "page_size",
        ),
        ("operation", "count", "next_page", "previous_page", "results", "request"),
        request_required=("operation",),
        result_required=("operation",),
    ),
    "ai_video.video_generation_requests.write": _io(
        (
            "operation",
            "request_id",
            "contact_id",
            "client_id",
            "template_id",
            "analysis_data",
            "analysis_source_id",
            "generation_mode",
            "priority",
            "idempotency_key",
        ),
        (
            "operation",
            "request_id",
            "status",
            "retry_count",
            "warnings",
            "voice_policy",
        ),
        request_required=("operation",),
        result_required=("operation", "request_id", "status"),
    ),
    "analytics.attribution_summary.read": _io(
        ("limit",), ("metrics", "latest"), result_required=("metrics", "latest")
    ),
    "analytics.home_overview.read": _io(
        ("window", "start_date", "end_date"),
        ("sequence_scope", "user_id", "overview", "last_30_days", "previous_30_days", "window", "generated_at"),
        result_required=("sequence_scope", "user_id", "overview", "last_30_days", "previous_30_days", "window", "generated_at"),
    ),
    "analytics.outcome_reporting.read": _io(
        ("limit",), ("metrics", "latest"), result_required=("metrics", "latest")
    ),
    "analytics.sequence_performance_rates.read": _io(
        ("limit", "sequence_id"),
        ("as_of", "metrics", "rates", "scope", "window"),
        result_required=("as_of", "metrics", "rates", "scope", "window"),
    ),
    "approvals.approval_queue.read": _APPROVAL_READ_IO,
    "approvals.approval_queue.write": _APPROVAL_WRITE_IO,
    "approvals.human_review_queue.read": _APPROVAL_READ_IO,
    "approvals.human_review_queue.write": _APPROVAL_WRITE_IO,
    "approvals.approval_draft.read": _io(
        ("draft_assignment_id",),
        ("approval_draft",),
        request_required=("draft_assignment_id",),
        result_required=("approval_draft",),
    ),
    "command_center_control_plane.episodic_approval.read": _io(
        ("approval_id", "limit", "status"),
        ("approvals",),
        result_required=("approvals",),
    ),
    # ``operation`` is decide (the default when omitted, so the Aria decide door's
    # five-field request stays valid) or defer ("Not now"). Decide validates its
    # own decision, key and version fields in the handler.
    "command_center_control_plane.episodic_approval.write": _io(
        (
            "approval_id",
            "decision",
            "decision_idempotency_key",
            "expected_version",
            "operation",
            "reason",
            "rejection_reason_code",
        ),
        ("approval", "operation"),
        request_required=("approval_id",),
        result_required=("approval", "operation"),
    ),
    "command_center_control_plane.pilot_mandate_governance.read": _io(
        ("limit", "mandate_id", "status"),
        ("mandates",),
        result_required=("mandates",),
    ),
    "command_center_control_plane.pilot_mandate_governance.write": _io(
        (
            "allowed_actions",
            "approval_checkpoints",
            "cost_budget_microunits",
            "effect_budget",
            "expires_at",
            "mandate_id",
            "mandate_version",
            "objective",
            "observations",
            "operation",
            "reason",
            "risk_ceiling",
            "stop_conditions",
            "success_criteria",
            "time_budget_seconds",
        ),
        ("mandate", "objective_met", "operation"),
        request_required=("operation",),
        result_required=("mandate", "operation"),
    ),
    "organization_knowledge.maintenance_decision.write": _io(
        ("item_ref", "decision", "reason", "action_receipt_id"),
        ("item_ref", "decision", "outcome", "action_receipt_id", "receipt"),
        request_required=("item_ref", "decision", "reason"),
        result_required=("item_ref", "decision", "outcome", "action_receipt_id", "receipt"),
    ),
    "organization_knowledge.brain_note.write": _io(
        ("title", "text", "category", "source_note"),
        ("slug", "title", "status", "category", "source_ref", "proposed_by", "proposed_at"),
        request_required=("title", "text"),
        result_required=("slug", "title", "status", "source_ref", "proposed_by", "proposed_at"),
    ),
    "capacitor.capacity_audit_evidence.read": _io(
        ("event_type", "id", "limit", "rep_email", "run_id"),
        ("audit_events", "count", "event_type_counts"),
        result_required=("audit_events", "count", "event_type_counts"),
    ),
    "capacitor.capacity_decision.read": _io(
        ("rep_candidate_source",),
        (
            "schema_version",
            "organization_timezone",
            "run_id",
            "run_local_date",
            "run_status",
            "computed_at",
            "data_as_of",
            "preview_revision",
            "permissions",
            "availability_reason",
            "decision",
            "forecast",
            "reps",
            "recommendations",
            "attention_items",
            "feasibility",
            "manager_adjustment",
            "freshness",
            "completion_evidence",
            "settings",
            "preview_receipt",
            "confirmation_receipt",
        ),
        result_required=(
            "schema_version",
            "organization_timezone",
            "run_id",
            "run_local_date",
            "run_status",
            "computed_at",
            "data_as_of",
            "preview_revision",
            "permissions",
            "availability_reason",
            "decision",
            "forecast",
            "reps",
            "recommendations",
            "attention_items",
            "feasibility",
            "manager_adjustment",
            "freshness",
            "completion_evidence",
            "settings",
            "preview_receipt",
            "confirmation_receipt",
        ),
    ),
    "capacitor.capacity_configuration.write": _io(
        (
            "anomaly_thresholds",
            "capacity_sync",
            "default_harness_key",
            "group",
            "operation",
            "operator_enabled",
            "preview_only",
            "values",
        ),
        (
            "anomaly_thresholds",
            "capacity_sync",
            "timezone_set",
            "feature_key",
            "licensed",
            "operator_enabled",
            "preview_only",
            "supported_setting_groups",
            "effective_enabled",
            "default_harness_key",
            "capability_action",
            "group",
            "operation",
            "pause_window",
            "organization_default_target",
            "saved_at",
            "settings",
            "status",
        ),
        result_required=(
            "feature_key",
            "licensed",
            "operator_enabled",
            "preview_only",
            "supported_setting_groups",
            "effective_enabled",
            "default_harness_key",
            "capability_action",
            "operation",
        ),
    ),
    "capacitor.capacity_priority_override.read": _io(
        ("harness_key", "id", "limit", "rep_email", "sequence_id"),
        ("overrides", "count"),
        result_required=("overrides", "count"),
    ),
    "capacitor.capacity_priority_override.write": _io(
        ("harness_key", "id", "operation", "priority_rank", "rep_email", "sequence"),
        ("override", "id", "created", "capability_action", "operation"),
        result_required=("override", "id", "created", "capability_action", "operation"),
    ),
    "capacitor.capacity_recommendation.read": _io(
        (
            "id",
            "limit",
            "lane_id",
            "positive_only",
            "recommendation_ids",
            "rep_email",
            "run_id",
            "run_statuses",
            "sequence_id",
        ),
        ("recommendations", "count"),
        result_required=("recommendations", "count"),
    ),
    "capacitor.capacity_rep_activity.read": _io(
        ("channel", "from", "group", "to"),
        ("from", "to", "push_tracking_since", "rows"),
        result_required=("from", "to", "rows"),
    ),
    "capacitor.capacity_target_evidence.read": _io(
        (),
        (
            "best",
            "lowest",
            "plannable_per_rep",
            "rep_count",
            "reps_within_10pct",
            "team_avg",
            "window_days",
        ),
        result_required=("window_days", "rep_count", "reps_within_10pct"),
    ),
    "capacitor.capacity_rep_budget.read": _io(
        ("id", "limit", "rep_email", "status"),
        ("budgets", "count"),
        result_required=("budgets", "count"),
    ),
    "capacitor.capacity_rep_budget.write": _io(
        (
            "carryover_ce",
            "carryover_mode",
            "daily_ce_budget",
            "id",
            "inbound_reserve_percent",
            "operation",
            "pto_ends_on",
            "pto_starts_on",
            "pto_strategy",
            "ramp_profile",
            "ramp_started_on",
            "rep_email",
            "status",
        ),
        ("budget", "id", "created", "capability_action", "operation"),
        result_required=("budget", "id", "created", "capability_action", "operation"),
    ),
    "capacitor.capacity_run_history.read": _io(
        ("id", "limit", "local_date", "status"),
        ("runs", "count", "status_counts"),
        result_required=("runs", "count", "status_counts"),
    ),
    "churn.churn_signal_detection.read": _io(
        ("limit",),
        ("events", "status_counts"),
        result_required=("events", "status_counts"),
    ),
    "churn.job_change_monitoring.read": _io(
        ("limit",), ("profiles", "metrics"), result_required=("profiles", "metrics")
    ),
    "churn.job_change_monitoring.write": _io(
        (
            "operation",
            "contact_id",
            "linkedin_url",
            "linkedin_id",
            "current_company",
            "current_title",
            "last_checked",
            "raw_profile_data",
            "engine_key",
            "budget_key",
            "capacity_requested",
        ),
        (
            "profile",
            "created",
            "operation",
            "capability_action",
            "capacity_decision_id",
            "capacity_decision",
            "capacity_reason_code",
        ),
        request_required=("contact_id", "linkedin_url"),
        result_required=("profile", "created", "operation", "capability_action"),
    ),
    "context_profiles.agent_context_pack_compilation.read": _io(
        ("surface", "limit", "include_inactive"),
        ("context_pack", "profile_count", "capability_action"),
        result_required=("context_pack", "profile_count", "capability_action"),
    ),
    "context_profiles.learning_signal_processing.read": _io(
        ("limit",),
        ("preferences", "metrics"),
        result_required=("preferences", "metrics"),
    ),
    "context_profiles.learning_signal_processing.write": _io(
        (
            "batch_size",
            "min_edit_magnitude",
            "engine_key",
            "budget_key",
            "capacity_requested",
        ),
        (
            "edits_processed",
            "preferences_created",
            "preferences_updated",
            "events_logged",
            "capability_action",
            "batch_size",
            "min_edit_magnitude",
            "capacity_decision_id",
            "capacity_decision",
            "capacity_reason_code",
        ),
        result_required=(
            "edits_processed",
            "preferences_created",
            "preferences_updated",
            "events_logged",
            "capability_action",
            "batch_size",
            "min_edit_magnitude",
        ),
    ),
    "integrations.contacts_read.read": _io(
        ("provider_keys",),
        (
            "capability",
            "providers",
            "ready_provider_keys",
            "provider_count",
            "ready_provider_count",
        ),
        result_required=(
            "capability",
            "providers",
            "ready_provider_keys",
            "provider_count",
            "ready_provider_count",
        ),
    ),
    "integrations.data_movement_observability.read": _io(
        ("limit",),
        ("sync_logs", "webhook_events", "mailgun_messages", "summary"),
        result_required=("sync_logs", "webhook_events", "mailgun_messages", "summary"),
    ),
    "integrations.email_send.read": _io(
        ("limit", "provider_keys"),
        ("capability", "providers", "mailgun_messages", "message_count"),
        result_required=(
            "capability",
            "providers",
            "mailgun_messages",
            "message_count",
        ),
    ),
    "integrations.email_send.write": _io(
        (
            "budget_key",
            "capacity_requested",
            "dry_run",
            "engine_key",
            "operation",
            "provider_key",
            "quota_requested",
            "subject",
            "to_email",
        ),
        (
            "capability",
            "operation",
            "provider_key",
            "provider",
            "dry_run",
            "planned",
            "send_created",
            "quota_requested",
            "recipient",
            "subject",
            "capacity_decision_id",
            "capacity_decision",
            "capacity_reason_code",
        ),
        result_required=(
            "capability",
            "operation",
            "provider_key",
            "provider",
            "dry_run",
            "planned",
            "send_created",
            "quota_requested",
            "recipient",
            "subject",
        ),
    ),
    "integrations.provider_configuration.write": _io(
        ("provider_key", "settings", "audit"),
        ("capability", "created", "provider", "audit_event"),
        request_required=("provider_key",),
        result_required=("capability", "created", "provider", "audit_event"),
    ),
    "integrations.provider_health.read": _io(
        (
            "active_modes",
            "include_cutover_provider_settings",
            "include_mailgun_attribution_messages",
            "include_mailgun_dns_health_settings",
            "include_provider_settings_by_key",
            "limit",
            "provider_keys",
            "since",
        ),
        (
            "providers",
            "mode_counts",
            "provider_settings_by_key",
            "cutover_provider_settings",
            "mailgun_attribution_messages",
            "mailgun_dns_health_settings",
        ),
        result_required=("providers", "mode_counts"),
    ),
    "integrations.provider_write_plan.write": _io(
        (
            "capacity_requested",
            "engine_key",
            "lineage_ids",
            "object_type",
            "operation",
            "provider_key",
            "provider_write_capability_key",
            "requested_mode",
            "safe_preview",
        ),
        (
            "capability",
            "provider_key",
            "provider_write_capability_key",
            "object_type",
            "operation",
            "requested_mode",
            "planned",
            "external_side_effect",
            "data_movement_event",
        ),
        result_required=(
            "capability",
            "provider_key",
            "provider_write_capability_key",
            "object_type",
            "operation",
            "requested_mode",
            "planned",
            "external_side_effect",
        ),
    ),
    "integrations.tasks_write.read": _io(
        ("object_type", "provider_key"),
        ("capability", "object_type", "provider_key", "providers", "provider_count"),
        result_required=(
            "capability",
            "object_type",
            "provider_key",
            "providers",
            "provider_count",
        ),
    ),
    "integrations.tasks_write.write": _io(
        (
            "budget_key",
            "capacity_requested",
            "dry_run",
            "engine_key",
            "enrollment_id",
            "mode",
            "object_type",
            "operation",
            "proposal_id",
            "provider_key",
            "quota_requested",
            "step_id",
        ),
        (
            "capability",
            "operation",
            "object_type",
            "provider_key",
            "dry_run",
            "quota_requested",
            "capacity_requested",
            "planned",
            "capacity_decision_id",
            "capacity_decision",
            "capacity_reason_code",
        ),
        result_required=(
            "capability",
            "operation",
            "object_type",
            "provider_key",
            "dry_run",
            "quota_requested",
            "capacity_requested",
            "planned",
        ),
    ),
    # Exactly the eight fields the dispatch re-authorization sends.  The request
    # schema is closed and is validated before the write-mode floor, so an
    # undeclared field would deny the door for a new reason.  capacity_requested
    # and quota_requested are deliberately absent from the request, and dry_run
    # is absent from the result: the dispatch performs a live provider write, so
    # echoing dry_run would record an untrue Command Center receipt.
    "integrations.tasks_write_reauthorization.write": _io(
        (
            "budget_key",
            "engine_key",
            "enrollment_id",
            "mode",
            "operation",
            "proposal_id",
            "provider_key",
            "step_id",
        ),
        (
            "capability",
            "operation",
            "object_type",
            "provider_key",
            "planned",
        ),
        result_required=(
            "capability",
            "operation",
            "object_type",
            "provider_key",
            "planned",
        ),
    ),
    "lanes_refill.refill_allocation.apply": _io(
        (
            "budget_key",
            "capacity_requested",
            "engine_key",
            "operation",
            "recommendation_ids",
            "run_id",
        ),
        (
            "organization_id",
            "applied",
            "reason",
            "run_id",
            "selected_recommendation_ids",
            "local_date",
            "recommendation_count",
            "capacity_requested",
            "capacity_remaining",
            "results",
            "completed_at",
            "capability_action",
            "capacity_decision_id",
            "capacity_decision",
            "capacity_reason_code",
        ),
        result_required=(
            "applied",
            "run_id",
            "capability_action",
            "capacity_requested",
        ),
    ),
    "lanes_refill.refill_materialization.apply": _io(
        (
            "budget_key",
            "capacity_requested",
            "engine_key",
            "filter_catalog_binding",
            "force",
            "lane_id",
            "max_ready_records",
            "operation",
            "sequence_id",
            "source_identity",
            "supply_authority_revision",
            "supply_episode_id",
        ),
        (
            "already_running",
            "not_due",
            "run",
            "run_id",
            "capacity_requested",
            "policy_contract_key",
            "policy_schema_version",
            "policy_plan",
            "capability_action",
            "capacity_decision_id",
            "capacity_decision",
            "capacity_reason_code",
            "source_identity",
            "supply_authority_revision",
            "supply_episode_id",
        ),
        request_required=("operation", "lane_id", "capacity_requested"),
        result_required=(
            "run_id",
            "capacity_requested",
            "policy_contract_key",
            "policy_schema_version",
            "policy_plan",
            "capability_action",
        ),
    ),
    "lanes_refill.refill_supply.read": _io(
        ("cursor", "limit", "owner_email"),
        ("source", "metrics", "attention", "lanes", "next_cursor"),
        result_required=("source", "metrics", "attention", "lanes"),
    ),
    "lanes_refill.refill_supply.apply": _io(
        ("observed_at", "operation"),
        (
            "operation",
            "observed_at",
            "evaluated",
            "healthy",
            "below_target",
            "blocked",
            "paused",
            "capability_action",
        ),
        request_required=("operation", "observed_at"),
        result_required=(
            "operation",
            "observed_at",
            "evaluated",
            "healthy",
            "below_target",
            "blocked",
            "paused",
            "capability_action",
        ),
    ),
    # Placeholder inventory: the published request and result schemas are the
    # Pydantic projection loaded below (its parity test holds the two equal), so
    # these tuples only satisfy the inventory parity check.
    "lanes_refill.lane_attention.read": _io(
        ("limit",),
        ("totals", "attention", "attention_total", "truncated"),
        result_required=("totals", "attention", "attention_total", "truncated"),
    ),
    "lanes_refill.operator_workspace.read": _io(
        (
            "operation",
            "lane_id",
            "sequence_id",
            "candidate_id",
            "cursor",
            "limit",
            "search",
            "sort",
            "status",
            "decision",
            "effect_status",
            "kind",
            "state",
            "enabled",
            "retired",
            "owner_email",
            "feed",
        ),
        (
            "operation",
            "source",
            "lane",
            "lanes",
            "owner_options",
            "runs",
            "candidates",
            "history",
            "metrics",
            "aggregates",
            "count",
            "results",
            "next_cursor",
            "attention",
            "rows",
            "state_counts",
            "capability_action",
        ),
        request_required=("operation",),
        result_required=("operation",),
    ),
    "lanes_refill.operator_preflight.read": _io(
        ("lane_id", "candidate_limit", "sample_count"),
        (
            "lane_id",
            "sequence_id",
            "read_only",
            "target_active_accounts",
            "active_accounts",
            "pending_review_accounts",
            "gap",
            "candidate_companies_considered",
            "hydrated_companies",
            "selected_companies",
            "selected_contacts",
            "company_rejections",
            "contact_rejections",
            "final_quality_rejections",
            "samples",
            "preflight",
            "operation",
            "capability_action",
        ),
        request_required=("lane_id",),
        result_required=(
            "operation",
            "lane_id",
            "preflight",
        ),
    ),
    "lanes_refill.operator_configuration.write": _io(
        (
            "operation",
            "lane_id",
            "sequence_id",
            "feed",
            "owner_emails",
            "owner_email",
            "owner_role",
            "owner_hubspot_id",
            "sender_source",
            "lane_type",
            "target_active_accounts",
            "contacts_per_account",
            "enabled",
            "review_mode",
            "priority_rank",
            "assigned_reviewer_id",
            "workspace_id",
            "workstream_id",
            "filter_catalog_id",
            "filter_catalog_version",
            "filter_catalog_digest",
            "source_constraints",
            "name",
            "filters",
            "guard_overrides",
            "cooldown_minutes",
            "recent_runs_shown",
            "crm_owner_field",
            "reentry_cooldown_days",
            "no_limit",
            "idempotency_key",
        ),
        (
            "operation",
            "lane",
            "created",
            "paused",
            "retired",
            "updated_fields",
            "capability_action",
        ),
        request_required=("operation", "idempotency_key"),
        result_required=("operation", "lane", "capability_action"),
    ),
    "lanes_refill.lane_contract.read": _io(
        (
            "operation",
            "version",
            "content",
            "sample",
            "binding",
            "objects",
            "refresh",
            "state",
            "tier",
            "reason",
            "q",
            "page",
            "lane_id",
            "facet",
            "run_id",
            "page_size",
            "stopped_at",
            "sequence_id",
            "probe",
        ),
        (
            "operation",
            "contract",
            "versions",
            "diagnostics",
            "secret_audit",
            "refusals",
            "shadow_report",
            "projection",
            "overview",
            "capabilities",
            "preflight",
            "scaffold",
            "crm_properties",
            "supply",
            "lane_editor",
            "lane_board",
            "lane_runs",
            "tenant_relations",
        ),
        request_required=("operation",),
        result_required=("operation",),
    ),
    "lanes_refill.lane_contract.write": _io(
        (
            "operation",
            "version",
            "content",
            "change_note",
            "full",
            "candidate_id",
            "email",
            "outcome",
            "lane_id",
            "force",
            "idempotency_key",
        ),
        (
            "operation",
            "contract",
            "previous_version",
            "discarded_version",
            "shadow_report",
            "promotion",
            "disposition",
            "run",
            "candidate",
            "capability_action",
        ),
        request_required=("operation", "idempotency_key"),
        result_required=("operation", "capability_action"),
    ),
    "lanes_refill.candidate_review.write": _io(
        (
            "operation",
            "lane_id",
            "candidate_id",
            "candidate_ids",
            "decision",
            "reason",
            "exclude",
            "idempotency_key",
        ),
        (
            "operation",
            "accepted",
            "candidate",
            "candidates",
            "decisions",
            "count",
            "requested_count",
            "accepted_count",
            "rejected_count",
            "error_count",
            "accepted_candidates",
            "rejected_candidates",
            "errors",
            "decision_receipt",
            "decision_receipts",
            "replayed",
            "effect_in_progress",
            "effect_in_progress_count",
            "effect_in_progress_candidates",
            "capability_action",
        ),
        request_required=("operation", "lane_id", "decision", "idempotency_key"),
        result_required=("operation", "capability_action"),
    ),
    "research_tables.materialization_audit.apply": _io(
        (
            "blocked_reason",
            "engine_key",
            "idempotency_key",
            "lineage_ids",
            "mode",
            "object_type",
            "operation",
            "provider_key",
            "safe_preview",
            "status",
        ),
        ("capability", "data_movement_event"),
        result_required=("capability", "data_movement_event"),
    ),
    "research_tables.readiness_supply.apply": _io(
        (
            "budget_key",
            "campaign_id",
            "capacity_requested",
            "engine_key",
            "operation",
            "readiness_ids",
            "workspace_id",
            "workstream_id",
            "_capability_capacity_decision_id",
            "_capability_capacity_decision",
            "_capability_capacity_reason_code",
        ),
        (
            "campaign_id",
            "workspace_id",
            "capacity_requested",
            "capacity_decision_id",
            "capacity_decision",
            "capacity_reason_code",
            "capability_action",
            "marked_ready_count",
            "operation",
            "readiness_ids",
            "readiness_statuses",
        ),
        request_required=("campaign_id",),
        result_required=("campaign_id", "operation", "capability_action"),
    ),
    "research_tables.research_database.read": _io(
        request=("kind", "version", "accounts_query", "expected_snapshot_revision", "effective_view_digest"),
        result=("schema_version", "disposition", "organization_id", "actor_id", "reference", "execution_binding", "source", "loaded_at", "matching_row_count", "database_row_count", "unique_account_count", "page", "page_size", "page_count", "rows", "facets", "facet_scope", "funnel", "funnel_scope", "citation_id"),
    ),
    "research_tables.readiness_supply.read": _io(
        ("operation", "ids", "limit", "status", "cursor", "workspace_id", "workstream_id"),
        (
            "operation",
            "rows",
            "row_count",
            "raw_record_count",
            "next_cursor",
            "status_counts",
            "records",
        ),
        # ``records`` belongs only to the call without an operation, and
        # ``rows`` only to ``list_rows``. ``status_counts`` is in both.
        result_required=("status_counts",),
    ),
    "research_tables.research_blueprint_explanation.read": _io(
        ("campaign_id", "workspace_id", "workstream_id"),
        ("artifact", "citations", "disposition", "schema_version"),
        result_required=("artifact", "citations", "disposition", "schema_version"),
    ),
    "research_tables.research_campaign_control.read": _io(
        ("campaign_id",),
        (
            "artifact",
            "campaign_id",
            "citations",
            "counts",
            "current_stage",
            "disposition",
            "engine_run_id",
            "engine_step_ids",
            "operation",
            "operational_authority_ref",
            "outbox_refs",
            "proof_authority_ref",
            "schema_version",
            "status",
            "terminal",
            "terminal_reason",
            "verse_outcome",
            "workspace_id",
            "workstream_id",
            "write_safe",
        ),
        request_required=("campaign_id",),
        result_required=(
            "artifact",
            "campaign_id",
            "citations",
            "disposition",
            "engine_run_id",
            "operation",
            "schema_version",
            "status",
            "terminal",
        ),
    ),
    "research_tables.research_campaign_control.write": _io(
        (
            "brief_filed_at",
            "brief_session_ref",
            "campaign_id",
            "engine_run_id",
            "handoff_mode",
            "ingress_key",
            "lane_supply",
            "natural_request",
            "operation",
            "parameters",
            "campaign_name",
            "checkpoint",
            "mode",
            "reason_code",
            "request_id",
            "request_key",
            "sequence_id",
            "workspace_id",
            "workstream_id",
        ),
        (
            "accepted",
            "campaign_created",
            "campaign_id",
            "capacity_decision_id",
            "correlation",
            "counts",
            "current_stage",
            "denial_reason",
            "engine_run_id",
            "engine_step_id",
            "engine_step_ids",
            "message",
            "mode",
            "operation",
            "operational_authority_ref",
            "outbox_ref",
            "outbox_refs",
            "policy_decision_id",
            "proof_authority_ref",
            "replayed",
            "request_hash",
            "stage",
            "status",
            "terminal",
            "terminal_reason",
            "verse_outcome",
            "workspace_id",
            "workstream_id",
            "write_safe",
        ),
        request_required=("operation",),
        result_required=("campaign_id", "engine_run_id", "operation", "status"),
    ),
    "research_tables.research_shortage_replenishment.read": _io(
        (
            "campaign_id",
            "correlation_id",
            "engine_run_id",
            "episode_id",
            "operation",
            "request_key",
            "shortage_request_id",
            "workspace_id",
            "workstream_id",
        ),
        (
            "accepted",
            "admitted_account_count",
            "admitted_delta",
            "attempt_index",
            "authority_revision",
            "campaign_id",
            "cancelled",
            "capacity_decision_id",
            "correlation_id",
            "denial_code",
            "denial_reason",
            "engine_run_id",
            "episode_id",
            "hold_account_count",
            "max_attempts",
            "operation",
            "policy_decision_id",
            "replayed",
            "request_key",
            "shortage_request_id",
            "workspace_id",
            "workstream_id",
            "status",
            "terminal",
            "terminal_reason",
            "rejected_account_count",
        ),
        request_required=(
            "campaign_id",
            "correlation_id",
            "engine_run_id",
            "operation",
            "request_key",
            "shortage_request_id",
            "workspace_id",
            "workstream_id",
        ),
        result_required=(
            "accepted",
            "campaign_id",
            "cancelled",
            "capacity_decision_id",
            "correlation_id",
            "denial_code",
            "denial_reason",
            "engine_run_id",
            "operation",
            "policy_decision_id",
            "replayed",
            "request_key",
            "shortage_request_id",
            "workspace_id",
            "workstream_id",
            "status",
            "terminal",
            "terminal_reason",
        ),
    ),
    "research_tables.research_shortage_replenishment.write": _io(
        (
            "_capability_capacity_decision",
            "_capability_capacity_decision_id",
            "_capability_capacity_reason_code",
            "budget_key",
            "campaign_id",
            "candidate_contact_limit",
            "capacity_requested",
            "correlation_id",
            "eligible_account_count",
            "engine_key",
            "engine_run_id",
            "episode_id",
            "filter_binding",
            "lane_id",
            "operation",
            "policy_fingerprint",
            "request_key",
            "required_account_count",
            "workspace_id",
            "workstream_id",
            "sequence_id",
            "shortage_request_id",
            "source_campaign_id",
            "source_freshness_slo_seconds",
        ),
        (
            "accepted",
            "admitted_account_count",
            "admitted_delta",
            "attempt_index",
            "authority_revision",
            "campaign_id",
            "cancelled",
            "capacity_decision",
            "capacity_decision_id",
            "capacity_reason_code",
            "correlation_id",
            "denial_code",
            "denial_reason",
            "engine_run_id",
            "episode_id",
            "hold_account_count",
            "max_attempts",
            "operation",
            "policy_decision_id",
            "replayed",
            "request_key",
            "shortage_request_id",
            "workspace_id",
            "workstream_id",
            "status",
            "terminal",
            "terminal_reason",
            "rejected_account_count",
        ),
        request_required=(
            "correlation_id",
            "operation",
            "request_key",
            "shortage_request_id",
            "workspace_id",
            "workstream_id",
        ),
        result_required=(
            "accepted",
            "campaign_id",
            "cancelled",
            "capacity_decision_id",
            "correlation_id",
            "denial_code",
            "denial_reason",
            "engine_run_id",
            "operation",
            "policy_decision_id",
            "replayed",
            "request_key",
            "shortage_request_id",
            "workspace_id",
            "workstream_id",
            "status",
            "terminal",
            "terminal_reason",
        ),
    ),
    "research_tables.research_filter_dimension_catalog.read": _io(
        (
            "catalog_digest",
            "catalog_id",
            "catalog_version",
            "source_constraints",
            "workspace_id",
            "workstream_id",
        ),
        (
            "catalog",
            "errors",
            "remediation",
            "resolved_constraints",
            "status",
            "workspace_id",
            "workstream_id",
        ),
        result_required=(
            "catalog",
            "errors",
            "remediation",
            "resolved_constraints",
            "status",
            "workspace_id",
            "workstream_id",
        ),
    ),
    "research_tables.research_bulk_enrich.write": _io(
        ("operation", "readiness_ids", "project", "reason", "request_key"),
        (
            "operation",
            "status",
            "requested",
            "started",
            "refused",
            "open_total",
            "results",
            "where_to_see",
        ),
        result_required=("operation", "status", "requested", "started", "refused", "results"),
    ),
    "research_tables.research_delivery.read": _io(
        (
            "operation",
            "target",
            "campaign_id",
            "project",
            "readiness_ids",
            "name",
            "format",
            "columns",
            "sequence_id",
        ),
        (
            "operation",
            "campaign_id",
            "pin",
            "target",
            "status",
            "mode",
            "delivery_id",
            "replayed",
            "counts",
            "delivered",
            "skipped",
            "destination",
            "where_to_see",
        ),
        request_required=("target",),
        result_required=("operation", "target", "status", "counts", "delivered", "skipped"),
    ),
    "research_tables.research_delivery.write": _io(
        (
            "operation",
            "campaign_id",
            "readiness_ids",
            "pin",
            "name",
            "format",
            "columns",
            "sequence_id",
            "request_key",
        ),
        (
            "operation",
            "campaign_id",
            "pin",
            "target",
            "status",
            "mode",
            "delivery_id",
            "replayed",
            "counts",
            "delivered",
            "skipped",
            "destination",
            "where_to_see",
        ),
        request_required=("operation", "campaign_id", "readiness_ids", "pin"),
        result_required=("operation", "target", "status", "counts", "delivered", "skipped"),
    ),
    "research_tables.research_gap_research.write": _io(
        ("campaign_id", "candidate_id", "gap_kinds", "reason", "request_key"),
        ("campaign_id", "engine_run_id", "gap_kinds", "operation", "status"),
        request_required=("campaign_id", "candidate_id", "gap_kinds"),
        result_required=(
            "campaign_id",
            "engine_run_id",
            "gap_kinds",
            "operation",
            "status",
        ),
    ),
    "research_tables.research_operational_summary.read": _io(
        (
            "latest_size",
            "operation",
            "sample_size",
            "window_days",
            "workspace_id",
            "workstream_id",
            "_access_scope",
            "_access_owner_ids",
        ),
        (
            "window",
            "readiness",
            "campaign_status_counts",
            "campaign_kind_counts",
            "stage_status_counts",
            "stage_kind_counts",
            "candidate_decision_counts",
            "readiness_status_counts",
            "account_output_status_counts",
            "contact_deliverability_counts",
            "delivery_status_counts",
            "latest_execution_configurations",
            "latest_campaigns",
            "latest_readiness_records",
            "latest_field_lineage",
            "latest_delivery_readbacks",
            "operation",
            "field_gaps",
        ),
        result_required=("window", "readiness"),
    ),
    "research_tables.research_promotion_proposal.write": _io(
        ("campaign_id", "rationale", "run_id", "subject_id", "subject_type", "target"),
        ("operation", "proposal", "status"),
        request_required=(
            "campaign_id",
            "run_id",
            "subject_id",
            "subject_type",
            "target",
        ),
        result_required=("operation", "proposal", "status"),
    ),
    "research_tables.research_proof_evidence.read": _io(
        (
            "campaign_ids",
            "candidate_ids",
            "delivery_readback_ids",
            "limit",
            "lineage_ids",
            "readiness_ids",
            "usage_event_ids",
            "data_movement_ids",
            "engine_run_ids",
            "workspace_id",
            "workstream_id",
            "_access_scope",
            "_access_owner_ids",
        ),
        (
            "campaigns",
            "candidates",
            "delivery_readbacks",
            "readiness_records",
            "field_lineage",
            "model_usage_events",
            "data_movement_events",
            "runtime_authorities",
        ),
        result_required=(
            "campaigns",
            "candidates",
            "delivery_readbacks",
            "readiness_records",
            "field_lineage",
            "model_usage_events",
            "data_movement_events",
            "runtime_authorities",
        ),
    ),
    "research_tables.research_truth_explanation.read": _io(
        ("campaign_id", "candidate_id", "fact_revision_ids", "question", "verdict_id"),
        ("artifact", "citations", "disposition", "schema_version"),
        request_required=("campaign_id",),
        result_required=("artifact", "citations", "disposition", "schema_version"),
    ),
    "research_tables.research_execution_configuration.read": _io(
        ("limit", "operation", "request_id", "workspace_id", "workstream_id"),
        (
            "status",
            "workspace_id",
            "workstream_id",
            "configuration",
            "campaigns",
            "campaign_count",
        ),
        result_required=("status", "workspace_id", "workstream_id", "campaigns"),
    ),
    "research_tables.research_execution_configuration.write": _io(
        (
            "configuration_key",
            "credential_refs",
            "defaults",
            "description",
            "dimensions",
            "name",
            "operation",
            "request_id",
            "safety_policy",
            "source_config",
            "workspace_id",
            "workstream_id",
        ),
        ("configuration", "created", "filter_dimensions", "operation"),
        request_required=("operation",),
        result_required=("configuration", "created", "operation"),
    ),
    "sequence_builder.readiness_candidate_acceptance.apply": _io(
        (
            "candidate_id",
            "capacity_requested",
            "sequence_id",
            "_capability_capacity_decision_id",
            "_capability_capacity_decision",
            "_capability_capacity_reason_code",
        ),
        (
            "candidate_id",
            "sequence_id",
            "capacity_requested",
            "capacity_decision_id",
            "capacity_decision",
            "capacity_reason_code",
            "capability_action",
        ),
        request_required=("candidate_id",),
        result_required=(
            "candidate_id",
            "sequence_id",
            "capacity_requested",
            "capacity_decision_id",
            "capacity_decision",
            "capacity_reason_code",
            "capability_action",
        ),
    ),
    "sequence_builder.sequence_draft_management.read": _io(
        ("ids", "limit", "status"),
        ("sequences", "status_counts"),
        result_required=("sequences", "status_counts"),
    ),
    "sequence_builder.sequence_draft_management.write": _io(
        (
            "approved_plan",
            "budget_key",
            "capacity_requested",
            "config",
            "description",
            "engine_key",
            "name",
            "operation",
            "research_criteria",
            "save_intent",
            "sequence_id",
            "sequence_type",
            "status",
            "steps",
        ),
        (
            "sequence",
            "sequence_id",
            "step_ids",
            "step_count",
            "updated_fields",
            "operation",
            "capability_action",
            "committed",
            "effect_state",
            "capacity_decision_id",
            "capacity_decision",
            "capacity_reason_code",
        ),
        request_required=("operation",),
        result_required=(
            "sequence",
            "sequence_id",
            "step_ids",
            "step_count",
            "updated_fields",
            "operation",
            "capability_action",
            "committed",
            "effect_state",
        ),
    ),
    "sequence_builder.enrollment_candidates.read": _io(
        ("limit", "search", "sequence_id", "status"),
        (
            "blocked_count",
            "candidates",
            "capability_action",
            "contract_version",
            "count",
            "read_status",
            "ready_count",
            "search",
            "sequence_id",
            "sequence_name",
            "sequence_status",
            "source",
            "status_filter",
            "total_count",
            "truncated",
        ),
        request_required=("sequence_id",),
        result_required=(
            "candidates",
            "count",
            "read_status",
            "ready_count",
            "total_count",
            "truncated",
        ),
    ),
    "sequence_builder.sequence_enrollment_state.read": _io(
        ("ids", "limit", "sequence_id", "status"),
        ("enrollments", "status_counts", "count", "total_count", "truncated"),
        result_required=("enrollments", "status_counts", "count", "total_count", "truncated"),
    ),
    "sequence_builder.sequence_enrollment_state.write": _io(
        (
            "capacity_requested",
            "completed_at",
            "contract_version",
            "current_step_id",
            "enrollment_id",
            "exit_reason",
            "last_action_at",
            "operation",
            "reason",
            "status",
            "target_step_id",
        ),
        (
            "enrollment",
            "updated_fields",
            "capability_action",
            "contract_version",
            "operation",
            "capacity_decision_id",
            "capacity_decision",
            "capacity_reason_code",
        ),
        request_required=("enrollment_id",),
        result_required=(
            "enrollment",
            "updated_fields",
            "capability_action",
            "contract_version",
            "operation",
        ),
    ),
    "sequence_builder.sequence_operational_summary.read": _io(
        (),
        (
            "sequences",
            "steps",
            "enrollments",
            "proposals",
            "readiness_policies",
            "readiness_lanes",
            "readiness_runs",
            "readiness_candidates",
            "lead_list_runs",
            "content_proposal_statuses",
            "outbound_home",
        ),
        result_required=(
            "sequences",
            "steps",
            "enrollments",
            "proposals",
            "readiness_policies",
            "readiness_lanes",
            "readiness_runs",
            "readiness_candidates",
            "lead_list_runs",
            "content_proposal_statuses",
            "outbound_home",
        ),
    ),
    "workspace_collaboration.workspace_artifact_versioning.read": _io(
        (
            "operation",
            "request_id",
            "version",
            "workspace_id",
            "workstream_id",
            "artifact_id",
        ),
        (
            "schema",
            "workspace_id",
            "artifact_id",
            "workspace",
            "membership",
            "workstreams",
            "artifacts",
            "activity",
            "versions",
            "limit",
            "extensions",
            "limits",
        ),
        request_required=("operation", "request_id", "version", "workspace_id"),
        result_required=("schema",),
    ),
    "workspace_collaboration.workspace_artifact_versioning.write": _io(
        (
            "operation",
            "request_id",
            "version",
            "workspace_id",
            "artifact_id",
            "artifact_kind",
            "title",
            "payload",
            "expected_version",
            "idempotency_key",
            "workstream_id",
            "aria_run_id",
            "quota_requested",
        ),
        (
            "schema",
            "workspace_id",
            "artifact_id",
            "artifact_version_id",
            "artifact_kind",
            "title",
            "version",
            "content_hash",
            "workstream_id",
            "aria_run_id",
            "created_at",
            "receipt",
        ),
        request_required=(
            "operation",
            "request_id",
            "version",
            "workspace_id",
            "artifact_kind",
            "title",
            "payload",
            "expected_version",
            "quota_requested",
        ),
        result_required=(
            "schema",
            "workspace_id",
            "artifact_id",
            "artifact_version_id",
            "artifact_kind",
            "title",
            "version",
            "content_hash",
            "created_at",
            "receipt",
        ),
    ),
    "workspace_collaboration.workspace_collaboration_management.read": _io(
        ("operation", "request_id", "version", "workspace_id", "workstream_id"),
        (
            "schema",
            "results",
            "workspace",
            "membership",
            "workstreams",
            "workstream",
            "artifacts",
            "activity",
            "extensions",
            "limits",
            "workspace_id",
            "workstream_id",
            "slug",
            "name",
            "objective",
            "status",
            "revision",
            "completed_at",
            "archived_at",
            "updated_at",
            "thread_binding_id",
            "thread_id",
        ),
        request_required=("operation", "request_id", "version"),
        result_required=("schema",),
    ),
    "workspace_collaboration.workspace_collaboration_management.write": _io(
        (
            "operation",
            "request_id",
            "version",
            "slug",
            "name",
            "description",
            "retention_days",
            "idempotency_key",
            "quota_requested",
            "workspace_id",
            "workstream_id",
            "user_id",
            "role",
            "objective",
            "action",
            "expected_revision",
        ),
        (
            "schema",
            "workspace_id",
            "slug",
            "name",
            "description",
            "status",
            "retention_days",
            "expires_at",
            "updated_at",
            "receipt",
            "membership_id",
            "role",
            "is_active",
            "workstream_id",
            "objective",
            "revision",
            "completed_at",
            "archived_at",
            "thread_binding_id",
            "thread_id",
        ),
        request_required=(
            "operation",
            "request_id",
            "version",
            "quota_requested",
        ),
        result_required=("receipt",),
    ),
}


if set(ACTION_IO_DECLARATIONS) != set(ACTION_DECLARATIONS):
    missing = sorted(set(ACTION_DECLARATIONS) - set(ACTION_IO_DECLARATIONS))
    extra = sorted(set(ACTION_IO_DECLARATIONS) - set(ACTION_DECLARATIONS))
    raise ValueError(
        f"capability action I/O inventory mismatch: missing={missing}, extra={extra}"
    )

for _action_key, _io_declaration in ACTION_IO_DECLARATIONS.items():
    _module_key = _action_key.split(".", 1)[0]
    ACTION_DECLARATIONS[_action_key].update(
        request_schema=_action_object_schema(
            _module_key,
            _io_declaration["request"],
            required=_io_declaration["request_required"],
        ),
        result_schema=_action_object_schema(
            _module_key,
            _io_declaration["result"],
            required=_io_declaration["result_required"],
        ),
        error_schema=dict(ERROR_SCHEMA),
    )

# An operator-declared objective is not one of the bounded scalar bags: the
# criteria are structured triples and the observations are operator-named
# metrics, so the generic per-field value schema would either reject both or
# accept anything. This action pins both shapes explicitly, at the action that
# accepts them, so the closed gateway schema states what an evaluation is.
_pilot_mandate_write = ACTION_DECLARATIONS[
    "command_center_control_plane.pilot_mandate_governance.write"
]
_pilot_mandate_write["request_schema"]["properties"]["success_criteria"] = deepcopy(
    _PILOT_SUCCESS_CRITERIA_SCHEMA
)
_pilot_mandate_write["request_schema"]["properties"]["observations"] = deepcopy(
    _PILOT_OBSERVATIONS_SCHEMA
)

# Both scoped pilot actions return the serializer's own object, so both results
# declare that exact closed shape: the detail/list read under ``mandates`` and
# every write branch (create, version, stop, revoke, evaluate_objective) under
# ``mandate``.
_pilot_mandate_write["result_schema"]["properties"]["mandate"] = deepcopy(
    _PILOT_MANDATE_SCHEMA
)
_pilot_mandate_read = ACTION_DECLARATIONS[
    "command_center_control_plane.pilot_mandate_governance.read"
]
_pilot_mandate_read["result_schema"]["properties"]["mandates"] = {
    "type": "array",
    "items": deepcopy(_PILOT_MANDATE_SCHEMA),
}

_maintenance_decision_key = "organization_knowledge.maintenance_decision.write"
_maintenance_decision = ACTION_DECLARATIONS[_maintenance_decision_key]
_maintenance_decision["request_schema"] = {
    "type": "object",
    "properties": {
        "item_ref": {
            "type": "string",
            "pattern": (
                r"^clean_up:(retire|merge|refresh):"
                r"\d{4}-(0[1-9]|1[0-2])-([0-2]\d|3[01]):[0-9a-f]{16}$"
            ),
        },
        "decision": {
            "type": "string",
            "enum": ["accept", "reject", "retract", "defer"],
        },
        "reason": {"type": "string", "minLength": 1, "maxLength": 1000},
        "action_receipt_id": {
            "oneOf": [
                {"type": "string", "format": "uuid"},
                {"type": "null"},
            ]
        },
    },
    "required": ["item_ref", "decision", "reason"],
    "additionalProperties": False,
}
_maintenance_decision["result_schema"] = {
    "type": "object",
    "properties": {
        "item_ref": {"type": "string"},
        "decision": {
            "type": "string",
            "enum": ["accept", "reject", "retract", "defer"],
        },
        "outcome": {
            "type": "string",
            "enum": ["actioned", "dismissed", "deferred"],
        },
        "action_receipt_id": {
            "oneOf": [
                {"type": "string", "format": "uuid"},
                {"type": "null"},
            ]
        },
        "receipt": {
            "type": "object",
            "properties": {
                "receipt_id": {"type": "string", "format": "uuid"},
                "request_id": {"type": "string"},
                "operation": {"const": "decide_maintenance_proposal"},
                "status": {"const": "succeeded"},
                "created_at": {"type": "string"},
            },
            "required": [
                "receipt_id",
                "request_id",
                "operation",
                "status",
                "created_at",
            ],
            "additionalProperties": False,
        },
    },
    "required": ["item_ref", "decision", "outcome", "action_receipt_id", "receipt"],
    "additionalProperties": False,
}
_maintenance_decision["mixed_initiative"] = {
    "intent": "Review one suggested Brain clean-up against its current claim.",
    "progress": "Check current access, revision, and effect evidence before recording a decision.",
    "consequence": "Accepting closes the suggestion only after its effect is proven; dismissing closes it without changing accepted knowledge.",
    "readback": "Show the recorded decision receipt and whether the suggestion remains open.",
    "approval": "Aria must ask the signed-in reviewer to approve this account change before execution.",
    "cancellation": "A pending Aria approval can be rejected; an append-only recorded decision cannot be changed.",
    "artifacts": "The decision and any prior effect are linked by governed receipt identifiers.",
}

_brain_note_key = "organization_knowledge.brain_note.write"
_brain_note = ACTION_DECLARATIONS[_brain_note_key]
_BRAIN_NOTE_CATEGORIES = [
    "Company",
    "Products",
    "Customers and ICP",
    "Messaging and voice",
    "Objections and competitors",
    "Playbooks",
    "Client and workspace notes",
]
_brain_note["request_schema"] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": 200},
        "text": {"type": "string", "minLength": 1, "maxLength": 2000},
        "category": {
            "type": "string",
            "enum": _BRAIN_NOTE_CATEGORIES,
            "description": (
                "The Brain category the note belongs under. Always send it: take it "
                "from what the person named, or choose the closest fit to the question."
            ),
        },
        "source_note": {"type": "string", "maxLength": 500},
    },
    "required": ["title", "text"],
    "additionalProperties": False,
}
_brain_note["result_schema"] = {
    "type": "object",
    "properties": {
        "slug": {"type": "string"},
        "title": {"type": "string"},
        "status": {"const": "proposed"},
        "category": {"type": "string"},
        "source_ref": {"type": "string"},
        "proposed_by": {"type": "string"},
        "proposed_at": {"type": "string"},
    },
    "required": ["slug", "title", "status", "source_ref", "proposed_by", "proposed_at"],
    "additionalProperties": False,
}
_brain_note["mixed_initiative"] = {
    "intent": "Propose one note for the company Brain from what the user asked Aria to remember.",
    "progress": "Check the note against the Brain, then file it as a proposal.",
    "consequence": "The note enters the Brain review queue as a proposal. It is not read as company knowledge until an administrator accepts it.",
    "readback": "Show the proposed note with its owner, source and date, and say it is waiting for review.",
    "approval": "Aria must ask the signed-in user to approve this account change before execution.",
    "cancellation": "A pending Aria approval can be rejected; a filed proposal can be dismissed in the Brain review queue.",
    "artifacts": "The proposal keeps its source, date and owner for the reviewer.",
}

# An ai_video request's analysis_data is written by the pipeline, not by the
# caller, and the SEO enrichment goes deeper than the generic bound. The real
# producer (ai_video/seo_runtime.py:633-642) writes
# analysis_data["seo_review"]["signals"][<page>]["openGraph"]["complete"], four
# object levels below analysis_data, while _bounded_json_map_schema() defaults
# to depth=3. The door therefore rejected its OWN detail reply for every
# request that had been SEO-enriched -- HTTP 400 "does not satisfy anyOf" --
# while the list route stayed green because AIVideoRequestListSerializer omits
# analysis_data. Widening depth=3 to depth=6 accepts the producer's real shape,
# which needs depth=4, and matches the in-file precedent at
# sequence_builder.sequence_draft_management.write.
#
# THE WIDENING IS ACTION-LOCAL AND ADDITIVE. It rewrites one field schema on
# one action's result. It does not touch _explicit_map_schema,
# _JSON_MAP_FIELDS, or _bounded_value_schema, so no other module, and no
# request schema, changes shape.
#
# The nested object schema is shared inside one call: _bounded_value_schema()
# assigns one bounded_object to every non-explicit result field, and that same
# dict is also the array branch's item schema. One assignment here therefore
# reaches every analysis_data placement in this result. That is intended --
# the placement is a field name, not a position. Select the branch by "type",
# never by its index in anyOf, which is build order and may change.
for _ai_video_read_field_schema in ACTION_DECLARATIONS[
    "ai_video.video_generation_requests.read"
]["result_schema"]["properties"].values():
    for _ai_video_read_branch in _ai_video_read_field_schema.get("anyOf", ()):
        if _ai_video_read_branch.get("type") != "object":
            continue
        if "analysis_data" in _ai_video_read_branch.get("properties", {}):
            _ai_video_read_branch["properties"]["analysis_data"] = (
                _bounded_json_map_schema(depth=6)
            )

# The outbound_home section composed from sequences/outbound_home_readers.py is
# five object levels deep: outbound_home > touches > coverage > task_leg >
# source_mix, where source_mix maps each provider completion source to its
# count. _bounded_json_map_schema() defaults to depth=3, which reaches only
# four object levels, so the door would reject its OWN result at
# touches.coverage.task_leg.source_mix. Widening this one field to depth=4
# accepts the producer's real shape.
#
# THE WIDENING IS ACTION-LOCAL AND ADDITIVE. It rewrites one field schema on
# one action's result. It does not touch _explicit_map_schema,
# _JSON_MAP_FIELDS, or _bounded_value_schema, so no other module, and no
# request schema, changes shape.
ACTION_DECLARATIONS["sequence_builder.sequence_operational_summary.read"][
    "result_schema"
]["properties"]["outbound_home"] = _bounded_json_map_schema(depth=4)

# The engine-home page's range selector asks this same read for a different
# page window, so the read gains ONE optional request field.
#
# THE ADDITION IS ACTION-LOCAL AND OPTIONAL. It is declared here because
# _action_object_schema() closes every action object with
# additionalProperties=False: a request field the schema does not name is
# rejected by the door before the handler runs, so the field cannot be added on
# the producer side alone. The action's I/O entry keeps request_required=(),
# so the empty object ``{}`` stays a valid request and the default 30-day read
# is unchanged; the read's own writer is the endpoint's token map in
# command_center/views.py. The reader itself enforces only the one-day lower
# bound, so the upper bound lives HERE, at the door: the agent tool surface can
# call this read directly, and an unbounded integer would reach the reader's
# date arithmetic and overflow it. 90 days is the largest window any caller can
# ask for.
ACTION_DECLARATIONS["sequence_builder.sequence_operational_summary.read"]["request_schema"][
    "properties"
]["page_window_days"] = {
    "type": "integer",
    "minimum": 1,
    "maximum": 90,
}

# Workspace reads have operation-specific result envelopes. Keep their nested
# shapes bounded without widening the shared schema builder for other modules.
for _workspace_action in (
    "workspace_collaboration.workspace_collaboration_management.read",
    "workspace_collaboration.workspace_artifact_versioning.read",
):
    _workspace_result = ACTION_DECLARATIONS[_workspace_action]["result_schema"][
        "properties"
    ]
    for _workspace_map_field in ("workspace", "membership", "extensions", "limits"):
        if _workspace_map_field in _workspace_result:
            _workspace_result[_workspace_map_field] = _bounded_json_map_schema(depth=5)
    for _workspace_rows_field in (
        "results",
        "workstreams",
        "artifacts",
        "activity",
        "versions",
    ):
        if _workspace_rows_field in _workspace_result:
            _workspace_result[_workspace_rows_field] = {
                "type": "array",
                "items": _bounded_json_map_schema(depth=5),
            }

for _workspace_write_action in (
    "workspace_collaboration.workspace_collaboration_management.write",
    "workspace_collaboration.workspace_artifact_versioning.write",
):
    _workspace_write_result = ACTION_DECLARATIONS[_workspace_write_action][
        "result_schema"
    ]["properties"]
    _workspace_write_result["receipt"] = _bounded_json_map_schema(depth=4)

# Starting Research from a natural-language brief has a deliberately typed
# parameter envelope.  The generic bounded-value schema also permits arrays,
# which makes a model-visible contract ambiguous and can turn valid criteria
# into an empty mapping at the handler boundary.
#
# THIS ENVELOPE IS BUILT BY THE DOOR, NOT BY THE CALLER. The door normalises its
# parameters with ``sequences.services.lead_list_pipeline``'s own validators, so
# every field those validators emit has to be declared here or the CLOSED schema
# below refuses a request the product authored, before any Research code runs.
# It did exactly that on the served build: the brief range survived the
# normaliser, this object did not declare it, and the request died at
# ``request_validation`` —
#   ``$.parameters.contacts_per_company: is not declared``
# (CapabilityInvocationReceipt bddd66df-89c1-40d6-aa8e-1e66cdf3ad8e, receipt
# 25aef7b9-9c20-48e4-b10a-0906c58b6255) — which the door answered as a generic
# 503 because an unrecognised refusal maps to "unavailable".
#
# The declaration is the fix, never the caller's data: nothing here clamps a
# count, drops a range, or rewrites what the operator asked for. Closure is
# unchanged too — a genuinely undeclared key still refuses, which is the whole
# point of ``additionalProperties: False``.
ACTION_DECLARATIONS["research_tables.research_campaign_control.write"][
    "request_schema"
]["properties"]["parameters"] = {
    "type": "object",
    "properties": {
        # The canonical brief the door normalises a brief body into. It is a
        # bounded map rather than a duplicate of the §4.1 contract: the brief is
        # validated by research_tables.brief_contract, and re-declaring it here
        # would be a second copy free to drift from the binding spec.
        "brief": _bounded_json_map_schema(depth=5),
        "brief_digest": {"type": "string", "minLength": 1},
        "brief_idempotency_key": {"type": "string", "minLength": 1},
        # A successor brief version is a legitimate future request, so this is a
        # non-empty string and not a const on today's "research_brief.v1".
        "brief_version": {"type": "string", "minLength": 1},
        "columns": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "companies": {"type": "integer", "minimum": 1},
        "company_type": {"type": "string"},
        "contact_constraints": {"type": "array", "items": {"type": "string"}},
        # Spec §4.2's range (ADR 0002: quantity is two numbers), plus the single
        # int the older brief carried — ``research_projects``
        # ``contacts_per_company_range`` reads both and uses the int as both
        # numbers, so refusing that shape here would refuse a legitimate older
        # brief the executor handles. No maximum is declared on purpose: the
        # executor's own ceiling is where a large range is resolved, and a
        # literal here could disagree with it exactly as the retired
        # ``requested_quantity`` ceiling once did. ``min <= max`` is not
        # expressible in this schema subset; the brief contract enforces it and
        # ``contacts_per_company_range`` normalises, so an inverted pair can
        # never narrow the floor below min.
        "contacts_per_company": {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "max": {"type": "integer", "minimum": 1},
                        "min": {"type": "integer", "minimum": 1},
                    },
                    "additionalProperties": False,
                },
                {"type": "integer", "minimum": 1},
            ]
        },
        "email_constraint": {"type": "string"},
        "exclusions": {"type": "array", "items": {"type": "string"}},
        # The normalisers' completeness marker (both paths set it), never a
        # value the capability decides from.
        "is_ready": {"type": "boolean"},
        "location": {"type": "string"},
        "locations": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "output": {"type": "string", "minLength": 1},
        # ONE number, one place: the fan-out executor's own ceiling, pinned as
        # `_RESEARCH_FANOUT_CEILING` at the top of this module and held to
        # `research_tables.limits.PROJECT_FANOUT_CEILING` by
        # command_center.tests.test_research_quantity_ceiling_schema. This
        # literal used to say 10 while the pipeline refused above 25, so a
        # request valid at this door could be rejected downstream and a request
        # valid downstream could be rejected here.
        "requested_quantity": {
            "type": "integer",
            "minimum": 1,
            "maximum": _RESEARCH_FANOUT_CEILING,
        },
        "requested_quantity_type": {
            "type": "string",
            "enum": ["contacts", "companies"],
        },
        "selected_subject_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "minItems": 1,
            "maxItems": _RESEARCH_FANOUT_CEILING,
            "uniqueItems": True,
        },
        "roles": {"type": "array", "items": {"type": "string"}},
        # The operator's own source choice, popped and normalised by the handler
        # (``research_projects.normalize_source_mode``): ``tam_first`` reads the
        # tenant's declared source first, ``net_new`` spends the whole request on
        # discovery. Undeclared here, a caller that names its choice was refused
        # at the door with ``$.parameters.source_mode: is not declared``.
        "source_mode": {
            "type": "string",
            "enum": ["tam_first", "net_new"],
        },
        # The brief's closest-role setting: a neighbouring role may stand in
        # only when the exact role has no public contact.
        "allow_closest_role": {"type": "boolean"},
        # The brief's size-filter choice: keep a company whose unit count is not
        # published, marked "size unverified" instead of dropping or guessing it.
        "include_unverified_size": {"type": "boolean"},
        # ``source`` is two independent switches (use the rows the project holds,
        # find net new; at least one on). The retired single values, a string or
        # null, still read: null is net new only, "project_table" is existing only.
        "source": {
            "anyOf": [
                {"type": "string"},
                {"type": "null"},
                {
                    "type": "object",
                    "properties": {
                        "version": {"type": "integer", "enum": [2]},
                        "existing": {"type": "boolean"},
                        "net_new": {"type": "boolean"},
                    },
                    "required": ["version", "existing", "net_new"],
                    "additionalProperties": False,
                },
                # V3 explicitly selects new-company supply without changing the v2 wire.
                {
                    "type": "object",
                    "properties": {
                        "version": {"type": "integer", "const": 3},
                        "existing": {"type": "boolean"},
                        "net_new": {"type": "boolean", "const": True},
                        "new_company_source": {"type": "string", "enum": ["tam_first", "net_new"]},
                    },
                    "required": ["version", "existing", "net_new", "new_company_source"],
                    "additionalProperties": False,
                },
            ]
        },
        # The two switches as the engine reads them, derived from ``source``.
        "source_modes": {
            "type": "object",
            "properties": {
                "existing": {"type": "boolean"},
                "net_new": {"type": "boolean"},
            },
            "required": ["existing", "net_new"],
            "additionalProperties": False,
        },
        "unit": {"type": "string"},
        "unit_bounds": {
            "type": "object",
            "properties": {
                "max": {"type": "integer", "minimum": 0},
                "min": {"type": "integer", "minimum": 0},
                "unit": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "unit_max": {"type": "integer", "minimum": 0},
        "unit_min": {"type": "integer", "minimum": 0},
    },
    "additionalProperties": False,
}
ACTION_DECLARATIONS["research_tables.research_campaign_control.write"][
    "request_schema"
]["allOf"] = [
    {
        "if": {"properties": {"operation": {"const": "start_from_brief"}}},
        "then": {"required": ["natural_request", "parameters"]},
    },
    # The spend gate's typed operator mode. ``dry_run`` is the default and spends
    # nothing; ``live`` requires an operator checkpoint, so a paid run can never
    # be started by a raw capability request without explicit authorization.
    {
        "if": {"properties": {"mode": {"const": "live"}}},
        "then": {"required": ["checkpoint"]},
    },
]
# THE RESULT SIDE, same defect class as the parameters declaration above and one
# deploy later: ``research_tables.capabilities`` returns the §6.1 shortfall
# branch when planning admits no child, carrying ``shortfall_reason`` so "your
# source was not read" is never reported as "we found nothing". The closed
# result envelope did not declare it, so an otherwise-admitted request died at
# ``denial_stage=result_validation``:
#   ``$.shortfall_reason: is not declared``
# (audit 301218cb-60a5-482f-9e80-d68dfce8506c at 23:57:09.414183Z, receipt
# 25aef7b9, status failed).
#
# ``capacity_decision`` and ``capacity_reason_code`` are declared for the same
# reason: the dispatcher itself injects them onto every capacity-gated result
# (command_center/capabilities.py, the ``setdefault`` block beside the result
# validation), so the spend/capacity path would have failed the identical way.
# Only keys that are actually emitted are declared; closure is unchanged.
ACTION_DECLARATIONS["research_tables.research_campaign_control.write"][
    "result_schema"
]["properties"].update(
    {
        "capacity_decision": {"type": "string"},
        "capacity_reason_code": {"type": "string"},
        "shortfall_reason": {"type": "string"},
    }
)
ACTION_DECLARATIONS["research_tables.research_campaign_control.write"][
    "request_schema"
]["properties"]["mode"] = {"type": "string", "enum": ["dry_run", "live"]}
# A list upload crosses the capability boundary only as an opaque reference.
ACTION_DECLARATIONS["research_tables.research_campaign_control.write"]["request_schema"]["properties"]["seed_source"] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["upload_id", "row_count", "company_count", "max_contacts_per_company"],
    "properties": {
        "upload_id": {"type": "string", "format": "uuid"},
        "row_count": {"type": "integer", "minimum": 1, "maximum": 10000},
        "company_count": {"type": "integer", "minimum": 1, "maximum": 200},
        "max_contacts_per_company": {"type": "integer", "minimum": 1, "maximum": 10},
    },
}
ACTION_DECLARATIONS["research_tables.research_campaign_control.write"]["result_schema"]["properties"]["admission_rows"] = {
    "type": "array", "maxItems": 10000,
    "items": {"type": "object", "additionalProperties": False, "required": ["row_number", "reason"],
              "properties": {"row_number": {"type": "integer", "minimum": 1},
                             "reason": {"type": "string", "enum": ["pending", "admission_unconfirmed"]}}},
}
# ``false`` starts a run whose rows never reach a lane, Ready or not (a proof or
# tuning run; research_tables/lane_supply.py, ADR 0020). Absent means true.
ACTION_DECLARATIONS["research_tables.research_campaign_control.write"][
    "request_schema"
]["properties"]["lane_supply"] = {"type": "boolean"}
ACTION_DECLARATIONS["research_tables.research_campaign_control.write"][
    "request_schema"
]["properties"]["checkpoint"] = {
    "type": "string",
    "minLength": 1,
    "maxLength": 200,
}
# The native Verse outcome response rides on the campaign result. Its nested
# cost/fields/citations sit deeper than the generic bounded value schema, so the
# two result fields are widened explicitly, exactly as the ai_video read does.
for _verse_result_action in (
    "research_tables.research_campaign_control.read",
    "research_tables.research_campaign_control.write",
):
    ACTION_DECLARATIONS[_verse_result_action]["result_schema"]["properties"][
        "verse_outcome"
    ] = _bounded_json_map_schema(depth=6)

# SEQ3-295 / SEQ3-296. Three typed additions, same defect class as the declarations above: a key the
# handler emits and the closed schema does not declare fails the whole call at result_validation.
#
# 1. The finished-project read spreads the delivery answer into ``artifact``
#    (``operator_readback.delivery_summary_for_campaign``). Its keys were never declared on the
#    cited-answer schema, so a finished project's status read failed closed. They are declared here,
#    on this action's own copy of the artifact schema only, with the couldn't-fill block typed.
_COULDNT_FILL_SUGGESTION_KEYS = ["allow_any_size", "expand_location", "widen_titles", "fewer_contacts"]
ACTION_DECLARATIONS["research_tables.research_campaign_control.read"]["result_schema"]["properties"][
    "artifact"
]["properties"].update(
    {
        "delivery_sentence": {"type": "string", "maxLength": 4000},
        "source_notice_sentence": {"type": "string", "maxLength": 4000},
        "delivered": {"type": "integer", "minimum": 0},
        "requested": {"type": "integer", "minimum": 0},
        "short": {"type": "integer", "minimum": 0},
        "adds_up": {"type": "boolean"},
        "closed_by": {"type": "string", "maxLength": 80},
        "summary_missing": {"type": "integer", "minimum": 0},
        "couldnt_fill_unavailable": {"type": "boolean"},
        "couldnt_fill": {
            "type": "object",
            "properties": {
                "schema_version": {"const": "research_couldnt_fill.v1"},
                "project_id": {"type": "string", "maxLength": 80},
                "campaign_id": {"type": "string", "maxLength": 80},
                "requested": {"type": "integer", "minimum": 1},
                "found": {"type": "integer", "minimum": 0},
                "remainder": {"type": "integer", "minimum": 1},
                "closed_by": {"type": "string", "maxLength": 80},
                "sentence": {"type": "string", "maxLength": 200},
                "suggestions": {
                    "type": "array",
                    "maxItems": 3,
                    "items": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "string", "enum": _COULDNT_FILL_SUGGESTION_KEYS},
                            "label": {"type": "string", "maxLength": 120},
                            "count": {"type": "integer", "minimum": 1},
                            "detail": {"type": "string", "maxLength": 200},
                        },
                        "required": ["key", "label", "count", "detail"],
                        "additionalProperties": False,
                    },
                },
                "authorizes": {"const": False},
            },
            "required": [
                "schema_version",
                "project_id",
                "campaign_id",
                "requested",
                "found",
                "remainder",
                "closed_by",
                "sentence",
                "suggestions",
                "authorizes",
            ],
            "additionalProperties": False,
        },
    }
)
# 2. A pick on the card: ``continue_remainder`` with the finished run and the one widening. The
#    server re-derives the remainder and the stored request; the client sends nothing else.
ACTION_DECLARATIONS["research_tables.research_campaign_control.write"]["request_schema"]["properties"][
    "parameters"
]["properties"]["widen"] = {"type": "string", "enum": _COULDNT_FILL_SUGGESTION_KEYS}
ACTION_DECLARATIONS["research_tables.research_campaign_control.write"]["request_schema"]["allOf"].append(
    {
        "if": {"properties": {"operation": {"const": "continue_remainder"}}},
        "then": {"required": ["campaign_id", "parameters"]},
    }
)
# 3. The field-gap ledger read (``research_tables.field_gap_ledger``): one typed operation on the
#    organization's operational summary. Tenant is the invocation's organization; nothing is accepted
#    from the request but the operation and the window.
_FIELD_GAP_COUNT = {"type": "integer", "minimum": 0}


def _field_gap_rows_schema(lines: int) -> dict[str, Any]:
    """One row per ledger field: needed, got, missing, the sources that filled it, the stop codes."""

    def _counted(name: str) -> dict[str, Any]:
        return {
            "type": "array",
            "maxItems": lines,
            "items": {
                "type": "object",
                "properties": {name: {"type": "string", "maxLength": 80}, "count": _FIELD_GAP_COUNT},
                "required": [name, "count"],
                "additionalProperties": False,
            },
        }

    return {
        "type": "array",
        "maxItems": 9,
        "items": {
            "type": "object",
            "properties": {
                "field": {
                    "type": "string",
                    "enum": [
                        "size",
                        "location",
                        "website",
                        "decision_maker",
                        "title_fit",
                        "email_found",
                        "email_verified",
                        "phone",
                        "crm_check",
                    ],
                },
                "label": {"type": "string", "maxLength": 80},
                "needed": _FIELD_GAP_COUNT,
                "got": _FIELD_GAP_COUNT,
                "missing": _FIELD_GAP_COUNT,
                "filled_by": _counted("source"),
                "stops": _counted("code"),
            },
            "required": ["field", "label", "needed", "got", "missing", "filled_by", "stops"],
            "additionalProperties": False,
        },
    }


_summary_read = ACTION_DECLARATIONS["research_tables.research_operational_summary.read"]
_summary_read["request_schema"]["properties"]["operation"] = {"type": "string", "enum": ["field_gaps"]}
_summary_read["request_schema"]["properties"]["window_days"] = {
    "type": "integer",
    "minimum": 1,
    "maximum": 90,
}
_summary_read["result_schema"]["properties"]["operation"] = {"type": "string", "enum": ["field_gaps"]}
_summary_read["result_schema"]["properties"]["field_gaps"] = {
    "type": "object",
    "properties": {
        "schema_version": {"const": "research_field_gap_ledger.v1"},
        "window_days": {"type": "integer", "minimum": 1, "maximum": 90},
        "since": {"type": "string", "maxLength": 40},
        "runs_read": _FIELD_GAP_COUNT,
        "runs_in_window": _FIELD_GAP_COUNT,
        "runs": {
            "type": "array",
            "maxItems": 25,
            "items": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "maxLength": 80},
                    "campaign_id": {"type": "string", "maxLength": 80},
                    "label": {"type": "string", "maxLength": 255},
                    "started_at": {"type": "string", "maxLength": 40},
                    "companies_tried": _FIELD_GAP_COUNT,
                    "fields": _field_gap_rows_schema(5),
                },
                "required": ["project_id", "campaign_id", "label", "started_at", "companies_tried", "fields"],
                "additionalProperties": False,
            },
        },
        "fields": _field_gap_rows_schema(20),
    },
    "required": ["schema_version", "window_days", "since", "runs_read", "runs_in_window", "runs", "fields"],
    "additionalProperties": False,
}

# Builder readback contains ordered steps with nested AI, conditional, video,
# and variant configuration. ``sequence`` is also a UUID field on Capacitor
# actions, so keep the object schema scoped to this action instead of changing
# every capability field with the same name.
# Only version 1 keeps this depth: the read/write loop further down resets
# ``sequence`` to depth 4 before versions 2-4 are captured, and version 4 widens
# ``sequence.steps`` again for a preserved step (see ``_collaborative_save``).
ACTION_DECLARATIONS["sequence_builder.sequence_draft_management.write"][
    "result_schema"
]["properties"]["sequence"] = _bounded_json_map_schema(depth=6)

# The candidate rows the Add people screen shows, projected to the fields an
# answer may quote. The generic bounded value schema cannot express an ARRAY OF
# CLOSED OBJECTS, so the item shape is declared here: without it a well-formed
# candidate list fails its own result contract (does not satisfy anyOf).
_CANDIDATE_ROW_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "contact_id": {"type": "string", "maxLength": 64},
        "name": {"type": "string", "maxLength": 300},
        "email": {"type": "string", "maxLength": 320},
        "company": {"type": "string", "maxLength": 300},
        "title": {"type": "string", "maxLength": 300},
        "status": {"type": "string", "enum": ["ready", "blocked"]},
        "verdict": {"type": "string", "maxLength": 500},
        "reason_code": {"type": "string", "maxLength": 120},
    },
    "required": ["contact_id", "status"],
}
ACTION_DECLARATIONS["sequence_builder.enrollment_candidates.read"]["result_schema"][
    "properties"
]["candidates"] = {
    "type": "array",
    "maxItems": 50,
    "items": _CANDIDATE_ROW_SCHEMA,
}

# Version 1 is the exact draft-only contract that existing pilot mandates and
# pending approval episodes authorized. Capture it before version 2 adds saved
# sequence step operations so old authority cannot silently widen.
_sequence_draft_read_v1 = deepcopy(
    ACTION_DECLARATIONS["sequence_builder.sequence_draft_management.read"]
)
_sequence_draft_read_v1["version"] = 1
_sequence_draft_write_v1 = deepcopy(
    ACTION_DECLARATIONS["sequence_builder.sequence_draft_management.write"]
)
_sequence_draft_write_v1["version"] = 1

_PROMOTION_UUID_SCHEMA = {
    "type": "string",
    "minLength": 36,
    "maxLength": 36,
    "pattern": (
        "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-"
        "[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
    ),
}

_SEQUENCE_STEP_EDIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "minProperties": 1,
    "properties": {
        "step_type": {
            "type": "string",
            "enum": [
                "email",
                "video",
                "sms",
                "delay",
                "conditional",
                "linkedin_message",
                "linkedin_connect",
                "phone_call",
                "task",
            ],
        },
        "delay_value": {
            "anyOf": [
                {"type": "null"},
                {"type": "integer", "minimum": 0},
            ]
        },
        "delay_unit": {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "string",
                    "enum": ["immediate", "hours", "days", "business_days"],
                },
            ]
        },
        "send_on_weekday": {
            "anyOf": [
                {"type": "null"},
                {"type": "integer", "minimum": 0, "maximum": 6},
            ]
        },
        "conditional_logic": {
            "anyOf": [{"type": "null"}, _bounded_json_map_schema(depth=3)]
        },
        "step_purpose": {"type": "string", "maxLength": 20},
        "subject_line_guidance": {"type": "string", "maxLength": 10_000},
        "use_professional_anecdotes": {"type": "boolean"},
        "use_personal_anecdotes": {"type": "boolean"},
        "use_company_pms": {"type": "boolean"},
        "use_company_size": {"type": "boolean"},
        "enable_ab_testing": {"type": "boolean"},
        "ab_test_type": {
            "type": "array",
            "maxItems": 8,
            "items": {"type": "string", "maxLength": 32},
        },
        "ab_variant_count": {"type": "integer", "minimum": 2, "maximum": 3},
        "ab_auto_winner_threshold": {"type": "integer", "minimum": 1},
        "ab_confidence_level": {"type": "integer", "minimum": 80, "maximum": 99},
        "ab_test_definition_mode": {"type": "string", "maxLength": 32},
        "ai_data_sources": {
            "type": "array",
            "maxItems": 50,
            "items": {"type": "string", "maxLength": 100},
        },
        "ai_instructions": {"type": "string", "maxLength": 50_000},
        "ai_config": _bounded_json_map_schema(depth=4),
        "video_config": _bounded_json_map_schema(depth=4),
        "always_require_review": {"type": "boolean"},
        "approval_override_reason": {"type": "string", "maxLength": 255},
    },
    "additionalProperties": False,
}

for _step_action in (
    "sequence_builder.sequence_draft_management.read",
    "sequence_builder.sequence_draft_management.write",
):
    ACTION_DECLARATIONS[_step_action]["request_schema"]["properties"]["sequence_id"] = (
        dict(_PROMOTION_UUID_SCHEMA)
    )

# The rates read returns one closed object the generic bounded-value builder
# cannot express: per-sequence rate rows carry keys (``open_rate`` and siblings)
# that are not in ``MODULE_FIELDS["analytics"]``. The overrides below are
# action-local and additive -- they rewrite one action's schemas and touch no
# shared builder, so no other module and no request schema changes shape.
ACTION_DECLARATIONS["analytics.sequence_performance_rates.read"][
    "result_schema"
] = _sequence_performance_rates_schema()
ACTION_DECLARATIONS["analytics.sequence_performance_rates.read"]["request_schema"][
    "properties"
]["sequence_id"] = {
    "anyOf": [
        {"type": "null"},
        dict(_PROMOTION_UUID_SCHEMA),
    ]
}
ACTION_DECLARATIONS["analytics.sequence_performance_rates.read"]["request_schema"][
    "properties"
]["limit"] = {
    "anyOf": [
        {"type": "null"},
        {"type": "integer", "minimum": 1, "maximum": 100},
    ]
}

_step_write_request = ACTION_DECLARATIONS[
    "sequence_builder.sequence_draft_management.write"
]["request_schema"]
_step_write_request["properties"].update(
    {
        "operation": {
            "type": "string",
            "enum": [
                "update_draft",
                "create_draft",
                "persist_draft",
                "add_step",
                "update_step",
                "delete_step",
                "reorder_steps",
            ],
        },
        "step_id": dict(_PROMOTION_UUID_SCHEMA),
        "step": _SEQUENCE_STEP_EDIT_SCHEMA,
        "position": {"type": "integer", "minimum": 1},
        "ordered_step_ids": {
            "type": "array",
            "minItems": 1,
            "maxItems": 100,
            "uniqueItems": True,
            "items": dict(_PROMOTION_UUID_SCHEMA),
        },
    }
)
ACTION_DECLARATIONS["sequence_builder.sequence_draft_management.read"][
    "request_schema"
]["properties"]["operation"] = {"type": "string", "enum": ["read_steps"]}
_step_read_result = ACTION_DECLARATIONS[
    "sequence_builder.sequence_draft_management.read"
]["result_schema"]["properties"]
_step_read_result["capability_action"] = {"type": "string", "maxLength": 255}
for _step_action in (
    "sequence_builder.sequence_draft_management.read",
    "sequence_builder.sequence_draft_management.write",
):
    _step_result = ACTION_DECLARATIONS[_step_action]["result_schema"]["properties"]
    _step_result["sequence"] = _bounded_json_map_schema(depth=4)
    _step_result["steps"] = {
        "type": "array",
        "maxItems": 100,
        "items": _bounded_json_map_schema(depth=4),
    }
_step_write_result = ACTION_DECLARATIONS[
    "sequence_builder.sequence_draft_management.write"
]["result_schema"]["properties"]
_step_write_result.update(
    {
        "updated_step_id": {
            "anyOf": [
                {"type": "null"},
                dict(_PROMOTION_UUID_SCHEMA),
            ]
        },
        "applied": {"type": "boolean"},
    }
)

# Version 2 is the exact draft-plus-saved-step contract that pilot mandates and
# pending approval episodes authorized before the lifecycle operations. Capture it
# complete here, after the saved-step widening above, so version 3 can add
# activate, pause, archive, clone and the coordinated duplicate_step without
# widening any authority that was pinned to version 2.
_sequence_draft_write_v2 = deepcopy(
    ACTION_DECLARATIONS["sequence_builder.sequence_draft_management.write"]
)
_sequence_draft_write_v2["version"] = 2

_LIFECYCLE_WRITE_OPERATIONS = ("activate", "pause", "archive", "clone", "duplicate_step")
_SEQUENCE_STATUS_SCHEMA = {
    "type": "string",
    "enum": ["draft", "active", "paused", "archived"],
}
_lifecycle_write_request = ACTION_DECLARATIONS["sequence_builder.sequence_draft_management.write"][
    "request_schema"
]["properties"]
_lifecycle_write_request["operation"]["enum"].extend(_LIFECYCLE_WRITE_OPERATIONS)
_lifecycle_write_request["contract_version"] = {"type": "integer", "enum": [3]}

# Spec 07 T-33: the sender-policy operation is added to the same version 3, after
# the version-2 declaration is captured above, so a version-2 request keeps
# refusing it exactly as it refuses the lifecycle operations. The policy payload
# is the same object the REST sender-policy route accepts; its authoring shape
# belongs to sender_policy_config, so the door only bounds it rather than
# restating the policy vocabulary here.
#
# THE PAYLOAD NEEDS A BOUNDED MAP, NOT THE GENERIC VALUE SCHEMA. The generic
# bounded object is CLOSED on this action's declared field names, so a policy
# object carrying ``schema_version``, ``policy`` or ``specific_rep`` matched no
# branch. The bounded JSON map admits arbitrary keys to a fixed depth, which is
# what an opaque-but-bounded policy object is.
_lifecycle_write_request["operation"]["enum"].append("set_sender_policy")
_lifecycle_write_request["sender_policy"] = _bounded_json_map_schema(depth=4)
_lifecycle_write_result = ACTION_DECLARATIONS["sequence_builder.sequence_draft_management.write"][
    "result_schema"
]["properties"]
_lifecycle_write_result["sender_policy"] = _bounded_json_map_schema(depth=4)
_lifecycle_write_result.update(
    {
        "status": dict(_SEQUENCE_STATUS_SCHEMA),
        "previous_status": dict(_SEQUENCE_STATUS_SCHEMA),
        "cloned_sequence_id": {
            "anyOf": [
                {"type": "null"},
                dict(_PROMOTION_UUID_SCHEMA),
            ]
        },
        "freed_enrollment_count": {"type": "integer", "minimum": 0},
        "change_log_version": {
            "anyOf": [
                {"type": "null"},
                {"type": "integer", "minimum": 1},
            ]
        },
        "backfilled_step_ids": {
            "type": "array",
            "maxItems": 100,
            "items": dict(_PROMOTION_UUID_SCHEMA),
        },
    }
)

# Capacitor manager controls are transport-facing policy inputs. Their request
# schemas must reject declared-but-invalid values before handlers touch tenant
# configuration or budget rows.
_CAPACITOR_DATE_SCHEMA = {
    "anyOf": [
        {"type": "null"},
        {
            "type": "string",
            "pattern": r"^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])$",
            "x-capability-domain-validator": "iso_date_v1",
        },
    ]
}
_NULLABLE_STRING_SCHEMA = {"anyOf": [{"type": "string"}, {"type": "null"}]}
_CAPACITOR_REQUIRED_DATE_SCHEMA = {
    "type": "string",
    "pattern": r"^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])$",
    "x-capability-domain-validator": "iso_date_v1",
}
_CAPACITOR_TARGET_MIX_SCHEMA = {
    "type": "object",
    "minProperties": 1,
    "properties": {
        "call": {"type": "number", "minimum": 1, "maximum": 500},
        "linkedin": {"type": "number", "minimum": 0, "maximum": 500},
        "manual_email": {"type": "number", "minimum": 0, "maximum": 500},
        "auto_email": {"type": "number", "minimum": 0, "maximum": 500},
        "custom": {"type": "number", "minimum": 0, "maximum": 500},
    },
    "additionalProperties": False,
}
_CAPACITOR_SETTING_GROUPS = (
    "team_targets",
    "calendar_targets",
    "rep_targets",
    "sequence_order",
    "channel_rates",
    "timing_review",
    "holidays",
)
_CAPACITOR_NONNEGATIVE_NUMBER_SCHEMA = {
    "type": "number",
    "minimum": 0,
}
_CAPACITOR_CHANNEL_MIX_SCHEMA = {
    "type": "object",
    "properties": {
        channel: _CAPACITOR_NONNEGATIVE_NUMBER_SCHEMA
        for channel in ("call", "linkedin", "manual_email", "auto_email", "custom")
    },
    "additionalProperties": False,
}
_CAPACITOR_RAMP_PROFILE_SCHEMA = {
    "type": "array",
    "minItems": 1,
    "maxItems": 32,
    "x-capability-domain-validator": "ramp_profile_v1",
    "items": {
        "type": "object",
        "required": ["day", "percent"],
        "properties": {
            "day": {"type": "integer", "minimum": 1, "maximum": 365},
            "percent": {"type": "integer", "minimum": 0, "maximum": 100},
        },
        "additionalProperties": False,
    },
}
_CAPACITOR_ANOMALY_THRESHOLDS_SCHEMA = {
    "type": "object",
    "properties": {
        "overdue_count": {"type": "integer", "minimum": 0},
        "volume_deviation_percent": {"type": "integer", "minimum": 0},
        "utilization_percent": {"type": "integer", "minimum": 0},
        "manual_pause": {"type": "boolean"},
        "new_lane_no_history": {"type": "boolean"},
    },
    "additionalProperties": False,
}
_CAPACITOR_TIMEZONE_SCHEMA = {
    "type": "string",
    "minLength": 1,
    "maxLength": 80,
}
_CAPACITOR_LOCAL_TIME_SCHEMA = {
    "type": "string",
    "pattern": r"^(?:[01]\d|2[0-3]):[0-5]\d$",
}


def _capacitor_group_values_schema(
    *,
    field: str,
    value_schema: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "type": "object",
        "required": [field],
        "properties": {field: dict(value_schema)},
        "additionalProperties": False,
    }


_CAPACITOR_CALENDAR_TARGET_SCHEMA = {
    "type": "object",
    "required": [
        "rep_key",
        "granularity",
        "period_start",
        "period_end",
        "target_ce",
        "channel_mix",
    ],
    "properties": {
        # A blank rep_key is allowed only with scope "organization"; the
        # serializer enforces the pairing.
        "rep_key": {"type": "string", "minLength": 0, "maxLength": 254},
        "scope": {"type": "string", "enum": ["rep", "organization"]},
        "name": {"type": "string", "maxLength": 120},
        "granularity": {"type": "string", "enum": ["day", "week", "month"]},
        "period_start": _CAPACITOR_REQUIRED_DATE_SCHEMA,
        "period_end": _CAPACITOR_REQUIRED_DATE_SCHEMA,
        "target_ce": _CAPACITOR_NONNEGATIVE_NUMBER_SCHEMA,
        "channel_mix": _CAPACITOR_CHANNEL_MIX_SCHEMA,
    },
    "additionalProperties": False,
}
_CAPACITOR_TIME_AWAY_STRATEGY_SCHEMA = {
    "type": "string",
    "enum": ["redistribute", "keep", "reduce_team_total"],
}
_CAPACITOR_TIME_AWAY_SCHEMA = {
    "type": "array",
    "maxItems": 64,
    "items": {
        "type": "object",
        "required": ["start", "end"],
        "properties": {
            "start": _CAPACITOR_REQUIRED_DATE_SCHEMA,
            "end": _CAPACITOR_REQUIRED_DATE_SCHEMA,
            "strategy": _CAPACITOR_TIME_AWAY_STRATEGY_SCHEMA,
        },
        "additionalProperties": False,
    },
}
_CAPACITOR_HOLIDAY_KINDS = ["us_federal", "company"]
_CAPACITOR_HOLIDAY_SCHEMA = {
    "type": "object",
    "required": ["date", "name", "kind"],
    "properties": {
        "date": _CAPACITOR_REQUIRED_DATE_SCHEMA,
        "name": {"type": "string", "minLength": 1, "maxLength": 120},
        "kind": {"type": "string", "enum": _CAPACITOR_HOLIDAY_KINDS},
    },
    "additionalProperties": False,
}
_CAPACITOR_REP_TARGET_SCHEMA = {
    "type": "object",
    "required": [
        "rep_key",
        "daily_ce_budget",
        "inbound_reserve_percent",
        "carryover_mode",
        "ramp_started_on",
        "ramp_profile",
        "pause_start",
        "pause_end",
        "pause_strategy",
    ],
    "properties": {
        "rep_key": {"type": "string", "minLength": 1, "maxLength": 254},
        "daily_ce_budget": _CAPACITOR_NONNEGATIVE_NUMBER_SCHEMA,
        # null follows the team default
        "inbound_reserve_percent": {
            "anyOf": [
                {"type": "null"},
                {"type": "number", "minimum": 0, "maximum": 100},
            ],
        },
        # read-only echo of the decision read model; accepted, never stored
        "inbound_reserve_percent_explicit": {"anyOf": [{"type": "null"}, {"type": "string"}]},
        "carryover_mode": {"type": "string", "enum": ["hold_back", "full_load"]},
        "ramp_started_on": _CAPACITOR_DATE_SCHEMA,
        "ramp_profile": _CAPACITOR_RAMP_PROFILE_SCHEMA,
        "pause_start": _CAPACITOR_DATE_SCHEMA,
        "pause_end": _CAPACITOR_DATE_SCHEMA,
        "pause_strategy": {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "string",
                    "enum": ["redistribute", "reduce_team_total"],
                },
            ],
        },
        "time_away": _CAPACITOR_TIME_AWAY_SCHEMA,
    },
    "additionalProperties": False,
}
# ADR crm-mode-ladder P1: the eligible senders are the one source of Add rep
# target candidates. The field stays on the wire with this single value.
_CAPACITOR_REP_CANDIDATE_SOURCES = ("eligible_senders",)
_CAPACITOR_SEQUENCE_ORDER_SCHEMA = {
    "type": "object",
    # A row without rep_key is a sequence-level priority (fans out to every
    # rep assigned to the sequence); the serializer owns that pairing.
    "required": ["sequence_id", "priority_rank"],
    "properties": {
        "rep_key": {"type": "string", "minLength": 1, "maxLength": 254},
        "sequence_id": dict(_PROMOTION_UUID_SCHEMA),
        "priority_rank": {"type": "integer", "minimum": 1, "maximum": 32767},
        "harness_key": {
            "type": "string",
            "minLength": 1,
            "maxLength": 80,
            "pattern": r"^[A-Za-z0-9_-]+$",
        },
    },
    "additionalProperties": False,
}
_CAPACITOR_CHANNEL_RATE_SCHEMA = {
    "type": "object",
    "required": ["channel", "workload_per_task"],
    "properties": {
        "channel": {
            "type": "string",
            "enum": ["call", "linkedin", "manual_email", "auto_email", "custom"],
        },
        "workload_per_task": _CAPACITOR_NONNEGATIVE_NUMBER_SCHEMA,
    },
    "additionalProperties": False,
}
_CAPACITOR_GROUP_VALUE_SCHEMAS = {
    "team_targets": _capacitor_group_values_schema(
        field="organization_default_target",
        value_schema=_CAPACITOR_TARGET_MIX_SCHEMA,
    ),
    "calendar_targets": _capacitor_group_values_schema(
        field="calendar_targets",
        value_schema={"type": "array", "items": _CAPACITOR_CALENDAR_TARGET_SCHEMA},
    ),
    "rep_targets": _capacitor_group_values_schema(
        field="reps",
        value_schema={"type": "array", "items": _CAPACITOR_REP_TARGET_SCHEMA},
    ),
    "sequence_order": _capacitor_group_values_schema(
        field="sequences",
        value_schema={"type": "array", "items": _CAPACITOR_SEQUENCE_ORDER_SCHEMA},
    ),
    "channel_rates": _capacitor_group_values_schema(
        field="channel_rates",
        value_schema={"type": "array", "items": _CAPACITOR_CHANNEL_RATE_SCHEMA},
    ),
    "holidays": _capacitor_group_values_schema(
        field="holidays",
        value_schema={
            "type": "array",
            "maxItems": 400,
            "items": _CAPACITOR_HOLIDAY_SCHEMA,
        },
    ),
    "timing_review": {
        "type": "object",
        "required": ["client_local_cutoff_time", "anomaly_thresholds"],
        "properties": {
            "client_local_cutoff_time": _CAPACITOR_LOCAL_TIME_SCHEMA,
            "timezone": _CAPACITOR_TIMEZONE_SCHEMA,
            "anomaly_thresholds": _CAPACITOR_ANOMALY_THRESHOLDS_SCHEMA,
        },
        "additionalProperties": False,
    },
}

# Optional on a team_targets save: absent leaves the stored team default unchanged,
# null clears it back to unset (reads as 15).  The team target itself is optional when the
# default is sent on its own.  The schema validator has no minProperties or object-level anyOf
# that keeps property checks, so a save carrying neither is rejected by the capacitor serializer.
_CAPACITOR_GROUP_VALUE_SCHEMAS["team_targets"]["required"] = []
_CAPACITOR_GROUP_VALUE_SCHEMAS["team_targets"]["properties"][
    "default_inbound_reserve_percent"
] = {
    "anyOf": [
        {"type": "null"},
        {"type": "number", "minimum": 0, "maximum": 100},
    ],
}
_capacitor_config_request = ACTION_DECLARATIONS[
    "capacitor.capacity_configuration.write"
]["request_schema"]
_capacitor_config_request.clear()
_capacitor_config_request_variants = [
    {
        "type": "object",
        "required": ["operation"],
        "properties": {
            "operation": {"const": "update_operator_config"},
            "operator_enabled": {"type": "boolean"},
            "turned_off": {"type": "boolean"},
            "preview_only": {"type": "boolean"},
            "default_harness_key": {
                "type": "string",
                "minLength": 1,
                "maxLength": 80,
                "pattern": r"^[A-Za-z0-9_-]+$",
            },
            "capacity_sync": _explicit_map_schema("capacity_sync"),
            "anomaly_thresholds": _CAPACITOR_ANOMALY_THRESHOLDS_SCHEMA,
        },
        "additionalProperties": False,
    },
    {
        "type": "object",
        "required": ["operation", "from_date", "to_date", "reason"],
        "properties": {
            "operation": {"const": "set_pause_window"},
            "from_date": _CAPACITOR_REQUIRED_DATE_SCHEMA,
            "to_date": _CAPACITOR_REQUIRED_DATE_SCHEMA,
            "reason": {"type": "string", "minLength": 1, "maxLength": 200},
        },
        "additionalProperties": False,
    },
    {
        "type": "object",
        "required": ["operation"],
        "properties": {"operation": {"const": "clear_pause_window"}},
        "additionalProperties": False,
    },
    *[
        {
            "type": "object",
            "required": ["operation", "group", "values"],
            "properties": {
                "operation": {"const": "update_settings_group"},
                "group": {"const": group},
                "values": _CAPACITOR_GROUP_VALUE_SCHEMAS[group],
            },
            "additionalProperties": False,
        }
        for group in _CAPACITOR_SETTING_GROUPS
    ],
]
_capacitor_config_request.update(
    {
        "type": "object",
        "properties": {
            "operation": {
                "type": "string",
                "enum": [
                    "update_operator_config",
                    "update_settings_group",
                    "set_pause_window",
                    "clear_pause_window",
                ],
            },
            "from_date": _CAPACITOR_REQUIRED_DATE_SCHEMA,
            "to_date": _CAPACITOR_REQUIRED_DATE_SCHEMA,
            "reason": {"type": "string", "minLength": 1, "maxLength": 200},
            "operator_enabled": {"type": "boolean"},
            "turned_off": {"type": "boolean"},
            "preview_only": {"type": "boolean"},
            "default_harness_key": {
                "type": "string",
                "minLength": 1,
                "maxLength": 80,
                "pattern": r"^[A-Za-z0-9_-]+$",
            },
            "capacity_sync": _explicit_map_schema("capacity_sync"),
            "anomaly_thresholds": _CAPACITOR_ANOMALY_THRESHOLDS_SCHEMA,
            "group": {
                "type": "string",
                "enum": list(_CAPACITOR_SETTING_GROUPS),
            },
            "values": {
                "oneOf": list(_CAPACITOR_GROUP_VALUE_SCHEMAS.values()),
            },
        },
        "additionalProperties": False,
        "oneOf": _capacitor_config_request_variants,
    }
)
_capacitor_config_result = ACTION_DECLARATIONS[
    "capacitor.capacity_configuration.write"
]["result_schema"]["properties"]
_capacitor_config_result["group"] = {
    "type": "string",
    "enum": list(_CAPACITOR_SETTING_GROUPS),
}
_capacitor_config_result["status"] = {"type": "string", "enum": ["saved"]}
_capacitor_config_result["saved_at"] = {"type": "string"}
_capacitor_config_result["organization_default_target"] = _CAPACITOR_TARGET_MIX_SCHEMA
_capacitor_config_result["preview_only"] = {"type": "boolean"}
_capacitor_config_result["supported_setting_groups"] = {
    "type": "array",
    "items": {"type": "string", "enum": list(_CAPACITOR_SETTING_GROUPS)},
}

_capacitor_budget_request = ACTION_DECLARATIONS["capacitor.capacity_rep_budget.write"][
    "request_schema"
]
_capacitor_budget_request["properties"].update(
    {
        "operation": {
            "type": "string",
            "enum": ["upsert_rep_ce_budget"],
        },
        # null follows the team default
        "inbound_reserve_percent": {
            "anyOf": [
                {"type": "null"},
                {"type": "number", "minimum": 0, "maximum": 100},
            ],
        },
        "carryover_mode": {
            "type": "string",
            "enum": ["hold_back", "full_load"],
        },
        "pto_strategy": {
            "type": "string",
            "enum": ["redistribute", "reduce_team_total"],
        },
        "ramp_started_on": _CAPACITOR_DATE_SCHEMA,
        "pto_starts_on": _CAPACITOR_DATE_SCHEMA,
        "pto_ends_on": _CAPACITOR_DATE_SCHEMA,
        "ramp_profile": {
            "type": "array",
            "minItems": 1,
            "maxItems": 32,
            "x-capability-domain-validator": "ramp_profile_v1",
            "items": {
                "type": "object",
                "required": ["day", "percent"],
                "properties": {
                    "day": {"type": "integer", "minimum": 1, "maximum": 365},
                    "percent": {"type": "number", "minimum": 0, "maximum": 100},
                },
                "additionalProperties": False,
            },
        },
    }
)
_capacitor_budget_request["required"] = ["operation"]

# Lanes operator inputs are transport-facing contracts. Keep their selector
# fields closed and bounded here so views cannot turn arbitrary query strings
# into database authority.
_LANES_UUID_SCHEMA = dict(_PROMOTION_UUID_SCHEMA)
_research_configuration_write_request = ACTION_DECLARATIONS[
    "research_tables.research_execution_configuration.write"
]["request_schema"]
_research_configuration_write_request["properties"]["operation"] = {
    "type": "string",
    "enum": ["create_revision", "save_filter_dimensions"],
}


_LANES_OPERATION_ENUMS = {
    "lanes_refill.operator_workspace.read": (
        "list",
        "readiness_summary",
        "detail",
        "owner_options",
        "runs",
        "candidates",
        "history",
    ),
    "lanes_refill.operator_configuration.write": (
        "create",
        "update",
        "pause",
        "retire",
    ),
    "lanes_refill.candidate_review.write": ("decision", "bulk_decision"),
    "lanes_refill.lane_contract.read": (
        "active",
        "versions",
        "detail",
        "diagnostics",
        "secret_audit",
        "activation_check",
        "projection",
        "overview",
        "capabilities",
        "preflight",
        "scaffold",
        "crm_properties",
        "supply",
        "lane_editor",
        "lane_board",
        "lane_runs",
        "tenant_relations",
    ),
    "lanes_refill.lane_contract.write": (
        "propose",
        "discard",
        "shadow",
        "activate",
        "promote",
        "record_outcome",
        "sweep",
        "retry",
        "reject",
    ),
}
for _lanes_action_key, _allowed_operations in _LANES_OPERATION_ENUMS.items():
    ACTION_DECLARATIONS[_lanes_action_key]["request_schema"]["properties"][
        "operation"
    ] = {
        "type": "string",
        "enum": list(_allowed_operations),
    }

_lanes_workspace_request = ACTION_DECLARATIONS["lanes_refill.operator_workspace.read"][
    "request_schema"
]
_lanes_workspace_request["properties"].update(
    {
        "lane_id": dict(_LANES_UUID_SCHEMA),
        "sequence_id": dict(_LANES_UUID_SCHEMA),
        "candidate_id": dict(_LANES_UUID_SCHEMA),
        "cursor": {"type": "string", "minLength": 1, "maxLength": 2048},
        "limit": {"type": "integer", "minimum": 1, "maximum": 250},
        "search": {"type": "string", "maxLength": 256},
        "sort": {
            "type": "string",
            "enum": [
                "sequence_name",
                "-sequence_name",
                "owner_email",
                "-owner_email",
                "state",
                "-state",
                "created_at",
                "-created_at",
                "updated_at",
                "-updated_at",
                "sort_order",
                "-sort_order",
                "started_at",
                "-started_at",
                "queue_position",
                "-queue_position",
            ],
        },
        "status": {
            "type": "string",
            "enum": [
                "running",
                "completed",
                "failed",
                "pending_review",
                "accepted",
                "rejected",
                # the other candidate statuses, so a review surface can poll the rows
                # an approval is still writing (RES-1) and the outcomes they settle to
                "approved_pending_effect",
                "failed_effect",
                "held_by_target",
                "invalidated",
                "recycled",
                "pre_queue",
            ],
        },
        # ``none`` keeps only lanes with no feed (and offers the CRM owner directory in
        # ``owner_options``), ``sequence`` only feeding lanes; absent keeps every lane
        "feed": {"type": "string", "enum": ["sequence", "none"]},
        "decision": {"type": "string", "enum": ["approve", "reject"]},
        "effect_status": {
            "type": "string",
            "enum": [
                "created",
                "running",
                "pending_approval",
                "blocked",
                "completed",
                "failed",
                "cancelled",
            ],
        },
        "kind": {
            "type": "string",
            "enum": ["run", "candidate", "decision", "effect", "audit"],
        },
        # ``attention`` keeps every lane the attention rule flags, whatever its state
        # (command_center_read_model.lane_attention_reasons)
        "state": {
            "type": "string",
            "enum": ["disabled", "review", "below_target", "healthy", "attention"],
        },
        "enabled": {
            "anyOf": [
                {"type": "boolean"},
                {"type": "string", "enum": ["true", "false", "1", "0"]},
            ]
        },
        "retired": {
            "anyOf": [
                {"type": "boolean"},
                {"type": "string", "enum": ["true", "false", "1", "0"]},
            ]
        },
    }
)

_lanes_preflight_request = ACTION_DECLARATIONS["lanes_refill.operator_preflight.read"][
    "request_schema"
]
_lanes_preflight_request["properties"]["lane_id"] = dict(_LANES_UUID_SCHEMA)
_lanes_preflight_request["properties"].update(
    {
        "candidate_limit": {"type": "integer", "minimum": 1, "maximum": 1000},
        "sample_count": {"type": "integer", "minimum": 0, "maximum": 25},
    }
)

_lanes_configuration_request = ACTION_DECLARATIONS[
    "lanes_refill.operator_configuration.write"
]["request_schema"]
for _identifier_field in (
    "lane_id",
    "sequence_id",
    "assigned_reviewer_id",
    "workspace_id",
    "workstream_id",
    "filter_catalog_id",
):
    _lanes_configuration_request["properties"][_identifier_field] = dict(
        _LANES_UUID_SCHEMA
    )
for _optional_identifier_field in (
    "assigned_reviewer_id",
    "workspace_id",
    "workstream_id",
    "filter_catalog_id",
):
    _lanes_configuration_request["properties"][_optional_identifier_field] = {
        "anyOf": [
            {"type": "null"},
            {"const": ""},
            dict(_LANES_UUID_SCHEMA),
        ]
    }
_lanes_configuration_request["properties"].update(
    {
        "target_active_accounts": {
            "type": "integer",
            "minimum": 1,
            "maximum": 100000,
        },
        "contacts_per_account": {"type": "integer", "minimum": 1, "maximum": 3},
        "priority_rank": {"type": "integer", "minimum": 0, "maximum": 10000},
        "enabled": {"type": "boolean"},
        "owner_email": {"type": "string", "minLength": 3, "maxLength": 254},
        # ``feed`` says whether the lane feeds a sequence; "none" is a lane with no
        # feed, so ``sequence_id`` is optional. ``owner_emails`` is the owner set.
        "feed": {"type": "string", "enum": ["sequence", "none"]},
        "owner_emails": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "minLength": 3, "maxLength": 254},
        },
        "owner_role": {"type": "string", "enum": ["SDR", "AE"]},
        "owner_hubspot_id": {"type": "string", "maxLength": 255},
        "lane_type": {
            "type": "string",
            "enum": ["fixed_list", "steady_state", "capped_pool"],
        },
        # blank or null follows the Lane Contract's lane_policy default (contract_lane_state)
        "review_mode": {
            "anyOf": [
                {"type": "null"},
                {"type": "string", "enum": ["", "human_review", "auto_accept"]},
            ]
        },
        "filter_catalog_version": {
            "anyOf": [
                {"type": "null"},
                {"type": "integer", "minimum": 1},
            ]
        },
        "filter_catalog_digest": {
            "type": "string",
            "maxLength": 128,
            "pattern": "^[0-9a-f]*$",
        },
        "source_constraints": {
            "type": "array",
            "maxItems": FILTER_CONSTRAINT_MAX_COUNT,
            "items": _filter_constraint_schema(resolved=False),
        },
        # Lane Contract fields (lanes/contract_lane_config.py): the filters are validated
        # against the organization's active contract catalog by the handler
        "name": {"type": "string", "maxLength": 120},
        "filters": _bounded_json_map_schema(depth=2),
        "guard_overrides": _bounded_json_map_schema(depth=1),
        "cooldown_minutes": {
            "anyOf": [{"type": "null"}, {"type": "integer", "minimum": 0, "maximum": 10080}]
        },
        "recent_runs_shown": {"type": "integer", "minimum": 1, "maximum": 50},
        # the lane's own CRM owner property, one of the contract's options; null follows the
        # contract's default (lanes/contract/owner_field.py)
        "crm_owner_field": {"anyOf": [{"type": "null"}, {"type": "string", "maxLength": 120}]},
        # days an account waits after its enrollment on this lane ends; null follows the
        # contract's lane_policy default (lanes/contract_lane_state.reentry_cooldown_days)
        "reentry_cooldown_days": {
            "anyOf": [{"type": "null"}, {"type": "integer", "minimum": 1, "maximum": 365}]
        },
        "no_limit": {
            "type": "array",
            "maxItems": 50,
            "items": {"type": "string", "minLength": 1, "maxLength": 120},
        },
        "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 255},
    }
)

_lanes_review_request = ACTION_DECLARATIONS["lanes_refill.candidate_review.write"][
    "request_schema"
]
_lanes_review_request["properties"].update(
    {
        "lane_id": dict(_LANES_UUID_SCHEMA),
        "candidate_id": dict(_LANES_UUID_SCHEMA),
        "candidate_ids": {
            "type": "array",
            "minItems": 1,
            "maxItems": 100,
            "uniqueItems": True,
            "items": dict(_LANES_UUID_SCHEMA),
        },
        "decision": {"type": "string", "enum": ["approve", "reject"]},
        "reason": {"type": "string", "maxLength": 500},
        # batch D (PR-6): the Skip's permanent exclusion of the person ("contact") or
        # the company ("company") from every lane and sequence. A scope, never a boolean; only
        # a single reject may carry it (the lanes handler refuses it on bulk or with approve)
        "exclude": {"type": "string", "enum": ["contact", "company"]},
        "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 255},
    }
)

# Exact Capacitor/Lanes inventory and Apply identities are closed below the
# action boundary. The generic module schema remains useful for older actions,
# but these nested contracts must reject misspelled fields and identity drift.
_nullable_string_schema = {
    "anyOf": [{"type": "null"}, {"type": "string"}],
}
_nullable_nonnegative_integer_schema = {
    "anyOf": [{"type": "null"}, {"type": "integer", "minimum": 0}],
}
_nullable_nonnegative_decimal_string_schema = {
    "anyOf": [
        {"type": "null"},
        {"type": "string", "pattern": r"^(?:0|[1-9][0-9]*)\.[0-9]{2}$"},
    ],
}
_capacitor_source_identity_schema = {
    "type": "object",
    "required": [
        "organization_id",
        "capacitor_run_id",
        "recommendation_id",
        "lane_id",
        "requested_count",
    ],
    "properties": {
        "organization_id": dict(_LANES_UUID_SCHEMA),
        "capacitor_run_id": dict(_LANES_UUID_SCHEMA),
        "recommendation_id": dict(_LANES_UUID_SCHEMA),
        "lane_id": dict(_LANES_UUID_SCHEMA),
        "requested_count": {"type": "integer", "minimum": 0},
    },
    "additionalProperties": False,
}

_materialization_action = ACTION_DECLARATIONS[
    "lanes_refill.refill_materialization.apply"
]
_materialization_action["request_schema"]["properties"]["source_identity"] = deepcopy(
    _capacitor_source_identity_schema
)
_materialization_action["result_schema"]["properties"]["source_identity"] = deepcopy(
    _capacitor_source_identity_schema
)

_recommendation_item_schema = {
    "type": "object",
    "required": [
        "id",
        "run_id",
        "lane_id",
        "sequence_id",
        "rep_email",
        "recommended_new_enrollments",
    ],
    "properties": {
        "id": dict(_LANES_UUID_SCHEMA),
        "run_id": dict(_LANES_UUID_SCHEMA),
        "run_status": {"type": "string"},
        "run_local_date": _nullable_string_schema,
        "run_decision_state": {"type": "string"},
        "run_applied": {"type": "boolean"},
        "recommendation_unit": _nullable_string_schema,
        "rep_email": {"type": "string", "maxLength": 254},
        # Empty only for pre-migration rows. Apply rejects that state.
        "lane_id": {"type": "string", "maxLength": 64},
        "sequence_id": dict(_LANES_UUID_SCHEMA),
        "sequence_name": {"type": "string", "maxLength": 200},
        "priority_rank": _nullable_nonnegative_integer_schema,
        "active_accounts": {"type": "integer", "minimum": 0},
        "target_active_accounts": {"type": "integer", "minimum": 0},
        "allocated_ce": {"type": "string"},
        "recommended_new_enrollments": {"type": "integer", "minimum": 0},
        "created_at": _nullable_string_schema,
        "run_degraded_reasons": {
            "type": "array",
            "items": {"type": "string", "maxLength": 200},
            "maxItems": 50,
        },
        "rep_pto_active": {"anyOf": [{"type": "null"}, {"type": "boolean"}]},
        "run_completed_at": _nullable_string_schema,
    },
    "additionalProperties": False,
}
ACTION_DECLARATIONS["capacitor.capacity_recommendation.read"]["result_schema"][
    "properties"
]["recommendations"] = {
    "type": "array",
    "items": _recommendation_item_schema,
}


def _capacitor_closed_object(
    fields: tuple[str, ...],
    *,
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    scalar = deepcopy(_SCALAR_SCHEMA)
    override_map = dict(overrides or {})
    return {
        "type": "object",
        "required": list(fields),
        "properties": {field: override_map.get(field, scalar) for field in fields},
        "additionalProperties": False,
    }


def _capacitor_time_away_decision_item() -> dict[str, Any]:
    # start/end are required; strategy is optional (tolerated when present).
    item = _capacitor_closed_object(
        ("start", "end"),
        overrides={
            "start": _CAPACITOR_REQUIRED_DATE_SCHEMA,
            "end": _CAPACITOR_REQUIRED_DATE_SCHEMA,
        },
    )
    item["properties"]["strategy"] = deepcopy(_CAPACITOR_TIME_AWAY_STRATEGY_SCHEMA)
    return item


def _capacitor_nullable(schema: Mapping[str, Any]) -> dict[str, Any]:
    return {"anyOf": [{"type": "null"}, dict(schema)]}


# Rep-activity and target-evidence reads: closed row and nullable-leader shapes, so a
# renamed or dropped field fails here and in the shared contract fixtures.
ACTION_DECLARATIONS["capacitor.capacity_rep_activity.read"]["result_schema"]["properties"][
    "rows"
] = {
    "type": "array",
    "items": _capacitor_closed_object(
        (
            "rep_email",
            "local_date",
            "channel",
            "assigned",
            "due",
            "completed",
            "overdue",
            "pushed",
            "pushed_twice_plus",
            "is_stale",
        )
    ),
}
for _leader in ("best", "lowest"):
    ACTION_DECLARATIONS["capacitor.capacity_target_evidence.read"]["result_schema"][
        "properties"
    ][_leader] = _capacitor_nullable(_capacitor_closed_object(("rep_email", "value")))

_decision_channel_schema = _capacitor_closed_object(
    (
        "channel",
        "target_count",
        "baseline_count",
        "recommended_count",
        "target_workload",
        "baseline_workload",
        "recommended_workload",
    ),
    overrides={
        "channel": {"type": "string"},
        **{
            field: _nullable_string_schema
            for field in (
                "target_count",
                "baseline_count",
                "recommended_count",
                "target_workload",
                "baseline_workload",
                "recommended_workload",
            )
        },
    },
)
_decision_day_schema = _capacitor_closed_object(
    (
        "local_date",
        "is_capacity_day",
        "target_total",
        "baseline_total",
        "recommended_total",
        "remaining_capacity",
        "baseline_utilization_percent",
        "recommended_utilization_percent",
        "status",
        "channels",
        "holiday_name",
    ),
    overrides={
        "holiday_name": _nullable_string_schema,
        "local_date": {
            "type": "string",
            "pattern": r"^\d{4}-(0[1-9]|1[0-2])-([0-2]\d|3[01])$",
        },
        "is_capacity_day": {"type": "boolean"},
        **{
            field: _nullable_string_schema
            for field in (
                "target_total",
                "baseline_total",
                "recommended_total",
                "remaining_capacity",
                "baseline_utilization_percent",
                "recommended_utilization_percent",
            )
        },
        "status": {"type": "string", "enum": ["no_capacity", "over", "on_track"]},
        "channels": {"type": "array", "items": _decision_channel_schema},
    },
)
_decision_forecast_schema = _capacitor_closed_object(
    ("horizon_start", "horizon_end", "days"),
    overrides={
        "horizon_start": _nullable_string_schema,
        "horizon_end": _nullable_string_schema,
        "days": {"type": "array", "items": _decision_day_schema},
    },
)
_decision_rep_channel_schema = _capacitor_closed_object(
    (
        "channel",
        "assigned_count",
        "completed_count",
        "outstanding_count",
        "target_count",
        "recommended_count",
    ),
    overrides={
        "channel": {"type": "string"},
        **{
            field: _nullable_nonnegative_integer_schema
            for field in ("assigned_count", "completed_count", "outstanding_count")
        },
        "target_count": _nullable_string_schema,
        "recommended_count": _nullable_string_schema,
    },
)
_decision_rep_schema = _capacitor_closed_object(
    (
        "rep_key",
        "rep_display_name",
        "rep_email",
        "target_total",
        "baseline_total",
        "recommended_total",
        "utilization_percent",
        "remaining_capacity",
        "unfinished_workload",
        "overdue_task_count",
        "inbound_reserve_percent",
        "inbound_reserve_workload",
        "ramp_percent",
        "pause_status",
        "pause_start",
        "pause_end",
        "pause_strategy",
        "carryover_mode",
        "status",
        "channels",
    ),
    overrides={
        **{
            field: {"type": "string"}
            for field in (
                "rep_key",
                "rep_display_name",
                "rep_email",
                "target_total",
                "baseline_total",
                "recommended_total",
                "remaining_capacity",
                "pause_status",
                "pause_strategy",
                "carryover_mode",
                "status",
            )
        },
        **{
            field: _nullable_string_schema
            for field in (
                "utilization_percent",
                "unfinished_workload",
                "inbound_reserve_percent",
                "inbound_reserve_workload",
                "ramp_percent",
                "pause_start",
                "pause_end",
            )
        },
        "overdue_task_count": _nullable_nonnegative_integer_schema,
        "channels": {"type": "array", "items": _decision_rep_channel_schema},
    },
)
_decision_supply_schema = _capacitor_closed_object(
    (
        "authority",
        "available_count",
        "complete",
        "freshness_status",
        "source_as_of",
        "blocker_code",
    ),
    overrides={
        "authority": {"type": "string"},
        "available_count": _nullable_nonnegative_integer_schema,
        "complete": {"type": "boolean"},
        "freshness_status": {
            "type": "string",
            "enum": ["fresh", "stale", "unknown", "failed"],
        },
        "source_as_of": _nullable_string_schema,
        "blocker_code": {"type": "string"},
    },
)
_decision_runway_schema = _capacitor_closed_object(
    (
        "status",
        "days_remaining",
        "expected_exhaustion_date",
        "limiting_reason_code",
    ),
    overrides={
        "status": {"type": "string"},
        "days_remaining": _nullable_nonnegative_decimal_string_schema,
        "expected_exhaustion_date": _nullable_string_schema,
        "limiting_reason_code": {"type": "string"},
    },
)
_decision_recommendation_schema = _capacitor_closed_object(
    (
        "recommendation_id",
        "lane_id",
        "sequence_id",
        "sequence_name",
        "rep_key",
        "rep_display_name",
        "priority_rank",
        "lane_type",
        "active_enrollment_count",
        "target_active_count",
        "recommended_start_count",
        "projected_workload_added",
        "explanation_codes",
        "status",
        "supply",
        "runway",
        "goes_to_approvals",
    ),
    overrides={
        "recommendation_id": dict(_LANES_UUID_SCHEMA),
        "lane_id": {"type": "string"},
        "sequence_id": dict(_LANES_UUID_SCHEMA),
        **{
            field: {"type": "string"}
            for field in (
                "sequence_name",
                "rep_key",
                "rep_display_name",
                "lane_type",
                "projected_workload_added",
                "status",
            )
        },
        "priority_rank": _nullable_nonnegative_integer_schema,
        "active_enrollment_count": {"type": "integer", "minimum": 0},
        "target_active_count": {"type": "integer", "minimum": 0},
        "recommended_start_count": {"type": "integer", "minimum": 0},
        "explanation_codes": {"type": "array", "items": {"type": "string"}},
        "supply": _decision_supply_schema,
        "runway": _decision_runway_schema,
        # True when the lane's new contacts wait in Approvals; a blank lane
        # review mode is human_review, so it reads true.
        "goes_to_approvals": {"type": "boolean"},
    },
)
# spec 02 per-rep hold: an OPTIONAL property (admitted after construction, so it is
# not required): read-only snapshot rows and payloads from before it stay valid and
# the schema is capacitor.decision.v1.1 (a minor version over v1).
_decision_recommendation_schema["properties"]["held"] = {"type": "boolean"}
_decision_attention_schema = _capacitor_closed_object(
    (
        "item_id",
        "category",
        "severity",
        "holds_confirmation",
        "rep_key",
        "sequence_id",
        "local_date",
        "reason_code",
    ),
    overrides={
        "item_id": {"type": "string"},
        "category": {"type": "string"},
        "severity": {"type": "string"},
        "holds_confirmation": {"type": "boolean"},
        "rep_key": _nullable_string_schema,
        "sequence_id": _capacitor_nullable(dict(_LANES_UUID_SCHEMA)),
        "local_date": {
            "type": "string",
            "pattern": r"^\d{4}-(0[1-9]|1[0-2])-([0-2]\d|3[01])$",
        },
        "reason_code": {"type": "string"},
    },
)
_decision_freshness_source_schema = _capacitor_closed_object(
    (
        "provider",
        "status",
        "source_as_of",
        "last_synced_at",
        "safe_error_code",
    ),
    overrides={
        "provider": {"type": "string"},
        "status": {"type": "string"},
        "source_as_of": _nullable_string_schema,
        "last_synced_at": _nullable_string_schema,
        "safe_error_code": {"type": "string"},
    },
)
_decision_confirmation_sequence_schema = _capacitor_closed_object(
    (
        "recommendation_id",
        "sequence_id",
        "requested_count",
        "materialized_count",
        "enrolled_count",
        "status",
        "reason_code",
    ),
    overrides={
        "requested_count": {"type": "integer", "minimum": 0},
        "materialized_count": {"type": "integer", "minimum": 0},
        "enrolled_count": {"type": "integer", "minimum": 0},
        "status": {
            "type": "string",
            "enum": ["materialized", "blocked", "failed", "replayed"],
        },
    },
)
_decision_confirmation_receipt_schema = _capacitor_closed_object(
    (
        "receipt_id",
        "preview_id",
        "preview_revision",
        "status",
        "requested_count",
        "materialized_count",
        "enrolled_count",
        "blocked_count",
        "completed_at",
        "replayed",
        "reason_code",
        "sequence_results",
    ),
    overrides={
        "receipt_id": dict(_LANES_UUID_SCHEMA),
        "preview_id": dict(_LANES_UUID_SCHEMA),
        "preview_revision": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "status": {
            "type": "string",
            # "applying": a request confirmed the preview and the worker is applying it (RES-1)
            "enum": ["applying", "applied", "partial", "blocked", "replayed"],
        },
        "requested_count": {"type": "integer", "minimum": 0},
        "materialized_count": {"type": "integer", "minimum": 0},
        "enrolled_count": {"type": "integer", "minimum": 0},
        "blocked_count": {"type": "integer", "minimum": 0},
        "replayed": {"type": "boolean"},
        "sequence_results": {
            "type": "array",
            "items": _decision_confirmation_sequence_schema,
        },
    },
)
_customer_outcome_channel_schema = _capacitor_closed_object(
    ("channel", "count"),
    overrides={"count": {"type": "integer", "minimum": 0}},
)
_customer_outcome_totals_schema = _capacitor_closed_object(
    (
        "prospect_count",
        "prospects_with_touches",
        "total_touch_count",
        "inside_engine_touch_count",
        "outside_engine_touch_count",
        "unknown_origin_touch_count",
        "crm_task_count",
        "outbound_email_count",
        "unmatched_touch_count",
    ),
    overrides={
        field: {"type": "integer", "minimum": 0}
        for field in (
            "prospect_count",
            "prospects_with_touches",
            "total_touch_count",
            "inside_engine_touch_count",
            "outside_engine_touch_count",
            "unknown_origin_touch_count",
            "crm_task_count",
            "outbound_email_count",
            "unmatched_touch_count",
        )
    },
)
_customer_outcome_prospect_schema = _capacitor_closed_object(
    (
        "prospect_id",
        "prospect_display_name",
        "company_name",
        "title",
        "rep_display_name",
        "sequence_id",
        "sequence_name",
        "inside_engine_touch_count",
        "outside_engine_touch_count",
        "unknown_origin_touch_count",
        "crm_task_count",
        "outbound_email_count",
        "total_touch_count",
        "last_touch_at",
        "channels",
    ),
    overrides={
        **{
            field: {"type": "integer", "minimum": 0}
            for field in (
                "inside_engine_touch_count",
                "outside_engine_touch_count",
                "unknown_origin_touch_count",
                "crm_task_count",
                "outbound_email_count",
                "total_touch_count",
            )
        },
        "last_touch_at": _nullable_string_schema,
        "channels": {"type": "array", "items": _customer_outcome_channel_schema},
    },
)
_customer_outcomes_schema = _capacitor_closed_object(
    (
        "schema_version",
        "source_snapshot_sha256",
        "source_window_start",
        "source_window_end",
        "task_origin_coverage",
        "totals",
        "channels",
        "prospects",
    ),
    overrides={
        "schema_version": {"type": "string", "enum": ["customer.operations.v1"]},
        "source_snapshot_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "task_origin_coverage": {
            "type": "string",
            "enum": ["complete", "partial", "unavailable"],
        },
        "totals": _customer_outcome_totals_schema,
        "channels": {"type": "array", "items": _customer_outcome_channel_schema},
        "prospects": {"type": "array", "items": _customer_outcome_prospect_schema},
    },
)
_decision_provider_failure_schema = _capacitor_closed_object(
    ("provider", "error_code", "count"),
    overrides={"count": {"type": "integer", "minimum": 0}},
)
_decision_task_feedback_schema = _capacitor_closed_object(
    (
        "local_date",
        "due_count",
        "completed_count",
        "overdue_count",
        "unfinished_overdue_count",
        "completed_ce",
        "overdue_ce",
        "unfinished_overdue_ce",
        "freshness_status",
        "source_synced_at",
        "cutoff_at",
        "provider_failures",
    ),
    overrides={
        **{
            field: {"type": "integer", "minimum": 0}
            for field in (
                "due_count",
                "completed_count",
                "overdue_count",
                "unfinished_overdue_count",
            )
        },
        "source_synced_at": _nullable_string_schema,
        "provider_failures": {
            "type": "array",
            "items": _decision_provider_failure_schema,
        },
    },
)
_decision_calendar_target_schema = _capacitor_closed_object(
    (
        "rep_key",
        "granularity",
        "period_start",
        "period_end",
        "target_ce",
        "channel_mix",
        "name",
        "scope",
    ),
    overrides={
        "name": {"type": "string"},
        "scope": {"type": "string", "enum": ["organization", "rep"]},
        "granularity": {"type": "string", "enum": ["day", "week", "month"]},
        "period_start": _CAPACITOR_REQUIRED_DATE_SCHEMA,
        "period_end": _CAPACITOR_REQUIRED_DATE_SCHEMA,
        "target_ce": {"type": "string"},
        "channel_mix": {"type": "object", "additionalProperties": {"type": "string"}},
    },
)
_decision_rep_setting_schema = _capacitor_closed_object(
    (
        "rep_key",
        "rep_display_name",
        "daily_ce_budget",
        "carryover_mode",
        "inbound_reserve_percent",
        "ramp_started_on",
        "ramp_profile",
        "pause_start",
        "pause_end",
        "pause_strategy",
        "time_away",
    ),
    overrides={
        "time_away": {
            "type": "array",
            "items": _capacitor_time_away_decision_item(),
        },
        "inbound_reserve_percent": _nullable_string_schema,
        "ramp_started_on": _CAPACITOR_DATE_SCHEMA,
        "ramp_profile": _CAPACITOR_RAMP_PROFILE_SCHEMA,
        "pause_start": _CAPACITOR_DATE_SCHEMA,
        "pause_end": _CAPACITOR_DATE_SCHEMA,
        "pause_strategy": _nullable_string_schema,
    },
)
_decision_sequence_setting_schema = _capacitor_closed_object(
    (
        "rep_key",
        "sequence_id",
        "sequence_name",
        "priority_rank",
        "harness_key",
        "can_edit",
        "edit_destination",
    ),
    overrides={
        "sequence_id": dict(_PROMOTION_UUID_SCHEMA),
        "priority_rank": _nullable_nonnegative_integer_schema,
        "can_edit": {"type": "boolean"},
        "edit_destination": _nullable_string_schema,
    },
)
_decision_channel_rate_schema = _capacitor_closed_object(
    ("channel", "workload_per_task"),
    overrides={
        "channel": {"type": "string"},
        "workload_per_task": {"type": "string"},
    },
)
_decision_settings_schema = _capacitor_closed_object(
    (
        "organization_default_target",
        "organization_target_ce",
        "calendar_targets",
        "channel_rates",
        "client_local_cutoff_time",
        "timezone",
        "anomaly_thresholds",
        "reps",
        "sequences",
        "holidays",
        "rep_target_candidate_source",
        "rep_target_candidates",
        "sequence_priorities",
        "timezone_set",
    ),
    overrides={
        "rep_target_candidate_source": {
            "type": "string",
            "enum": list(_CAPACITOR_REP_CANDIDATE_SOURCES),
        },
        "rep_target_candidates": {
            "type": "array",
            "maxItems": 500,
            "items": _capacitor_closed_object(
                ("rep_key", "display_name", "source", "voice_status", "readiness"),
                overrides={
                    "rep_key": {"type": "string"},
                    "display_name": {"type": "string"},
                    "source": {
                        "type": "string",
                        "enum": list(_CAPACITOR_REP_CANDIDATE_SOURCES),
                    },
                    # The eligible sender's status words (outbound_engine vocabulary),
                    # shown as picker badges; a free string so the vocabulary can grow.
                    "voice_status": {"type": "string"},
                    "readiness": {"type": "string"},
                },
            ),
        },
        "sequence_priorities": {
            "type": "array",
            "items": _capacitor_closed_object(
                (
                    "sequence_id",
                    "sequence_name",
                    "harness_key",
                    "priority_rank",
                    "uniform",
                    "rep_count",
                    "reps",
                ),
                overrides={
                    "sequence_id": dict(_PROMOTION_UUID_SCHEMA),
                    "sequence_name": {"type": "string"},
                    "harness_key": {"type": "string"},
                    "priority_rank": _nullable_nonnegative_integer_schema,
                    "uniform": {"type": "boolean"},
                    "rep_count": {"type": "integer", "minimum": 0},
                    "reps": {
                        "type": "array",
                        "items": _capacitor_closed_object(
                            ("rep_key", "priority_rank"),
                            overrides={
                                "rep_key": {"type": "string"},
                                "priority_rank": _nullable_nonnegative_integer_schema,
                            },
                        ),
                    },
                },
            ),
        },
        "timezone_set": {"type": "boolean"},
        "holidays": {
            "type": "array",
            "items": _capacitor_closed_object(
                ("date", "name", "kind"),
                overrides={
                    "date": _CAPACITOR_REQUIRED_DATE_SCHEMA,
                    "name": {"type": "string"},
                    "kind": {"type": "string", "enum": _CAPACITOR_HOLIDAY_KINDS},
                },
            ),
        },
        "organization_default_target": {
            "anyOf": [
                {"type": "null"},
                _CAPACITOR_TARGET_MIX_SCHEMA,
            ]
        },
        "organization_target_ce": {
            "anyOf": [{"type": "null"}, {"type": "number", "minimum": 0}]
        },
        "calendar_targets": {
            "type": "array",
            "items": _decision_calendar_target_schema,
        },
        "channel_rates": {"type": "array", "items": _decision_channel_rate_schema},
        "client_local_cutoff_time": _nullable_string_schema,
        "timezone": _nullable_string_schema,
        "anomaly_thresholds": {
            "type": "object",
            "properties": {
                "overdue_count": {"type": "integer", "minimum": 0},
                "volume_deviation_percent": {"type": "integer", "minimum": 0},
                "utilization_percent": {"type": "integer", "minimum": 0},
                "manual_pause": {"type": "boolean"},
                "new_lane_no_history": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "reps": {"type": "array", "items": _decision_rep_setting_schema},
        "sequences": {"type": "array", "items": _decision_sequence_setting_schema},
    },
)
# Optional property admission: a stored decision without the team default still validates.
_decision_settings_schema["properties"]["default_inbound_reserve_percent"] = {"type": "string"}
# Optional admission: null means the rep follows the team default.
_decision_rep_setting_schema["properties"]["inbound_reserve_percent_explicit"] = dict(
    _nullable_string_schema
)
_capacitor_config_result_variants = [
    {
        "type": "object",
        "required": [
            "feature_key",
            "licensed",
            "operator_enabled",
            "preview_only",
            "supported_setting_groups",
            "effective_enabled",
            "default_harness_key",
            "capability_action",
            "operation",
        ],
        "properties": {
            "feature_key": {"type": "string"},
            "licensed": {"type": "boolean"},
            "operator_enabled": {"type": "boolean"},
            # A-14: the run state ("running" | "paused") the frontend contract
            # already expects, derived from the same operator_enabled switch.
            # Optional property admission: the legacy payload without it still
            # validates, and required stays unchanged.
            "run_status": {"type": "string", "enum": ["running", "paused", "off"]},
            "preview_only": {"type": "boolean"},
            "supported_setting_groups": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": list(_CAPACITOR_SETTING_GROUPS),
                },
            },
            "effective_enabled": {"type": "boolean"},
            "default_harness_key": {
                "type": "string",
                "minLength": 1,
                "maxLength": 80,
                "pattern": r"^[A-Za-z0-9_-]+$",
            },
            "capacity_sync": _explicit_map_schema("capacity_sync"),
            # A-6b: true only when the organization stored its own timezone.
            "timezone_set": {"type": "boolean"},
            "anomaly_thresholds": _CAPACITOR_ANOMALY_THRESHOLDS_SCHEMA,
            "capability_action": {"const": "write"},
            "operation": {"const": "update_operator_config"},
        },
        "additionalProperties": False,
    },
    {
        "type": "object",
        "required": ["group", "status", "saved_at", "settings"],
        "properties": {
            "group": {
                "type": "string",
                "enum": list(_CAPACITOR_SETTING_GROUPS),
            },
            "status": {"const": "saved"},
            "saved_at": {"type": "string"},
            "settings": _decision_settings_schema,
        },
        "additionalProperties": False,
    },
    # spec 01: the pause-window writes answer with the stored window, or null once cleared
    {
        "type": "object",
        "required": ["operation", "pause_window", "capability_action"],
        "properties": {
            "operation": {"enum": ["set_pause_window", "clear_pause_window"]},
            "capability_action": {"const": "write"},
            "pause_window": {
                "oneOf": [
                    {"type": "null"},
                    {
                        "type": "object",
                        "required": ["from_date", "to_date", "reason", "set_by", "set_at"],
                        "properties": {
                            "from_date": _CAPACITOR_REQUIRED_DATE_SCHEMA,
                            "to_date": _CAPACITOR_REQUIRED_DATE_SCHEMA,
                            "reason": {"type": "string"},
                            "set_by": _NULLABLE_STRING_SCHEMA,
                            "set_at": _NULLABLE_STRING_SCHEMA,
                        },
                        "additionalProperties": False,
                    },
                ]
            },
        },
        "additionalProperties": False,
    },
]
ACTION_DECLARATIONS["capacitor.capacity_configuration.write"]["result_schema"] = {
    "type": "object",
    "properties": {
        **_capacitor_config_result_variants[0]["properties"],
        **_capacitor_config_result_variants[1]["properties"],
        "operation": {
            "enum": ["update_operator_config", "set_pause_window", "clear_pause_window"]
        },
        "pause_window": _capacitor_config_result_variants[2]["properties"]["pause_window"],
    },
    "additionalProperties": False,
    "oneOf": _capacitor_config_result_variants,
}
_decision_result_schema = _capacitor_closed_object(
    (
        "schema_version",
        "organization_timezone",
        "run_id",
        "run_local_date",
        "run_status",
        "computed_at",
        "data_as_of",
        "data_provenance",
        "preview_revision",
        "permissions",
        "availability_reason",
        "decision",
        "forecast",
        "reps",
        "recommendations",
        "attention_items",
        "feasibility",
        "manager_adjustment",
        "freshness",
        "completion_evidence",
        "customer_outcomes",
        "overview_evidence",
        "settings",
        "preview_receipt",
        "confirmation_receipt",
    ),
    overrides={
        "schema_version": {"type": "string", "enum": ["capacitor.decision.v1.1"]},
        "organization_timezone": _nullable_string_schema,
        "run_id": _capacitor_nullable(dict(_LANES_UUID_SCHEMA)),
        "run_local_date": _nullable_string_schema,
        "run_status": _nullable_string_schema,
        "computed_at": _nullable_string_schema,
        "data_as_of": _nullable_string_schema,
        "data_provenance": _capacitor_nullable(
            _capacitor_closed_object(
                (
                    "kind",
                    "client_name",
                    "source_as_of",
                    "read_only",
                    "synthetic",
                    "anonymized",
                ),
                overrides={
                    "kind": {"type": "string", "enum": ["production_snapshot"]},
                    "client_name": {"type": "string"},
                    "source_as_of": {"type": "string"},
                    "read_only": {"type": "boolean"},
                    "synthetic": {"type": "boolean"},
                    "anonymized": {"type": "boolean"},
                },
            )
        ),
        "preview_revision": _capacitor_nullable(
            {"type": "string", "pattern": "^[0-9a-f]{64}$"}
        ),
        "availability_reason": {"type": "string"},
        "permissions": _capacitor_closed_object(
            ("can_read", "can_preview", "can_confirm", "can_edit_settings"),
            overrides={
                field: {"type": "boolean"}
                for field in (
                    "can_read",
                    "can_preview",
                    "can_confirm",
                    "can_edit_settings",
                )
            },
        ),
        "decision": _capacitor_nullable(
            _capacitor_closed_object(
                (
                    "state",
                    "recommended_start_count",
                    "affected_rep_count",
                    "affected_sequence_count",
                    "over_capacity_day_count",
                    "under_capacity_day_count",
                    "degraded_reason_codes",
                    "explanation_codes",
                    "confirmation_allowed",
                    "confirmation_block_code",
                    "manager_decision_required",
                ),
                overrides={
                    "state": {
                        "type": "string",
                        "enum": ["held", "needs_review", "on_track"],
                    },
                    **{
                        field: {"type": "integer", "minimum": 0}
                        for field in (
                            "recommended_start_count",
                            "affected_rep_count",
                            "affected_sequence_count",
                            "over_capacity_day_count",
                            "under_capacity_day_count",
                        )
                    },
                    # A-14: a degraded run says why instead of the page
                    # guessing (missing lane supply, lane read truncated).
                    "degraded_reason_codes": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "explanation_codes": {"type": "array", "items": {"type": "string"}},
                    "confirmation_allowed": {"type": "boolean"},
                    "manager_decision_required": {"type": "boolean"},
                },
            )
        ),
        "forecast": _capacitor_nullable(_decision_forecast_schema),
        "reps": {"type": "array", "items": _decision_rep_schema},
        "recommendations": {
            "type": "array",
            "items": _decision_recommendation_schema,
        },
        "attention_items": {"type": "array", "items": _decision_attention_schema},
        "feasibility": _capacitor_nullable(
            _capacitor_closed_object(
                (
                    "status",
                    "requested_target",
                    "suggested_target",
                    "maximum_sustainable_target",
                    "limiting_sequence_id",
                    "limiting_channel",
                    "reason_codes",
                ),
                overrides={
                    "requested_target": _nullable_string_schema,
                    "suggested_target": _nullable_string_schema,
                    "maximum_sustainable_target": _nullable_string_schema,
                    "limiting_sequence_id": _nullable_string_schema,
                    "limiting_channel": _nullable_string_schema,
                    "reason_codes": {"type": "array", "items": {"type": "string"}},
                },
            )
        ),
        "manager_adjustment": _capacitor_nullable(
            _capacitor_closed_object(
                (
                    "status",
                    "choice",
                    "recorded_at",
                    "recorded_by",
                    "consequence_codes",
                ),
                overrides={
                    "choice": _capacitor_nullable(
                        {
                            "type": "string",
                            "enum": [
                                "use_capacitor_recommended_target",
                                "keep_my_target_for_this_preview",
                            ],
                        }
                    ),
                    "consequence_codes": {"type": "array", "items": {"type": "string"}},
                },
            )
        ),
        "freshness": _capacitor_nullable(
            _capacitor_closed_object(
                (
                    "overall_status",
                    "completion_cutoff_at",
                    "latest_completion_at",
                    "latest_sync_at",
                    "age_seconds",
                    "sources",
                ),
                overrides={
                    "overall_status": {"type": "string"},
                    "completion_cutoff_at": _nullable_string_schema,
                    "latest_completion_at": _nullable_string_schema,
                    "latest_sync_at": _nullable_string_schema,
                    "age_seconds": _nullable_nonnegative_integer_schema,
                    "sources": {
                        "type": "array",
                        "items": _decision_freshness_source_schema,
                    },
                },
            )
        ),
        "completion_evidence": {
            "type": "array",
            "items": _capacitor_closed_object(
                (
                    "rep_key",
                    "local_date",
                    "channel",
                    "assigned_count",
                    "completed_count",
                    "outstanding_count",
                    "overdue_count",
                    "workload_assigned",
                    "workload_completed",
                    "workload_outstanding",
                    "is_stale",
                ),
                overrides={
                    "rep_key": {"type": "string"},
                    "local_date": _nullable_string_schema,
                    "channel": {"type": "string"},
                    **{
                        field: _nullable_nonnegative_integer_schema
                        for field in (
                            "assigned_count",
                            "completed_count",
                            "outstanding_count",
                            "overdue_count",
                        )
                    },
                    **{
                        field: _nullable_string_schema
                        for field in (
                            "workload_assigned",
                            "workload_completed",
                            "workload_outstanding",
                        )
                    },
                    "is_stale": {"type": "boolean"},
                },
            ),
        },
        "customer_outcomes": _capacitor_nullable(_customer_outcomes_schema),
        "overview_evidence": _capacitor_nullable(
            _capacitor_closed_object(
                (
                    "schema_version",
                    "source",
                    "people_count",
                    "tasks_count",
                    "emails_count",
                    "enabled_lanes_count",
                    "sequence_contribution",
                    "sequences",
                    "generated_at",
                ),
                overrides={
                    "schema_version": {
                        "type": "string",
                        "enum": ["capacitor.overview_evidence.v1"],
                    },
                    "source": {
                        "type": "string",
                        "enum": ["live", "imported_snapshot"],
                    },
                    **{
                        field: {"type": "integer", "minimum": 0}
                        for field in ("people_count", "tasks_count", "emails_count")
                    },
                    "enabled_lanes_count": _capacitor_nullable(
                        {"type": "integer", "minimum": 0}
                    ),
                    "sequence_contribution": {
                        "type": "array",
                        "items": _capacitor_closed_object(
                            (
                                "sequence_id",
                                "sequence_name",
                                "people_count",
                                "share_percent",
                            ),
                            overrides={
                                "people_count": {"type": "integer", "minimum": 0},
                                "share_percent": _nullable_string_schema,
                            },
                        ),
                    },
                    "sequences": {
                        "type": "array",
                        "items": _capacitor_closed_object(
                            (
                                "sequence_id",
                                "sequence_name",
                                "people_count",
                                "task_count",
                                "email_count",
                                "provider_confirmed_complete_count",
                                "overdue_count",
                                "delivered_count",
                            ),
                            overrides={
                                **{
                                    field: {"type": "integer", "minimum": 0}
                                    for field in (
                                        "people_count",
                                        "task_count",
                                        "email_count",
                                        "provider_confirmed_complete_count",
                                        "overdue_count",
                                        "delivered_count",
                                    )
                                },
                            },
                        ),
                    },
                },
            ),
        ),
        "settings": _capacitor_nullable(_decision_settings_schema),
        "preview_receipt": _capacitor_nullable(
            _capacitor_closed_object(
                (
                    "preview_id",
                    "preview_revision",
                    "created_at",
                    "status",
                    "recommended_start_count",
                    "affected_sequence_count",
                    "no_external_effects",
                    "stale_after",
                ),
                overrides={
                    "preview_id": dict(_LANES_UUID_SCHEMA),
                    "preview_revision": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "created_at": {"type": "string"},
                    "status": {"type": "string", "enum": ["ready"]},
                    "recommended_start_count": {"type": "integer", "minimum": 0},
                    "affected_sequence_count": {"type": "integer", "minimum": 0},
                    "no_external_effects": {"type": "boolean"},
                    "stale_after": {"type": "string"},
                },
            )
        ),
        "confirmation_receipt": _capacitor_nullable(
            _decision_confirmation_receipt_schema
        ),
    },
)
ACTION_DECLARATIONS["capacitor.capacity_decision.read"]["request_schema"] = {
    "type": "object",
    "properties": {
        "rep_candidate_source": {
            "type": "string",
            "enum": list(_CAPACITOR_REP_CANDIDATE_SOURCES),
        },
    },
    "additionalProperties": False,
}
# spec 02 per-rep hold: the run's held reps and the review scope, OPTIONAL top-level
# properties (not required), under the capacitor.decision.v1.1 minor version.
# a hold reason's observed value and limit: a number, string or flag, or the lane ids
# a "new lane has no history" hold names
_HELD_REASON_VALUE_SCHEMA = {
    "anyOf": [*deepcopy(_SCALAR_SCHEMA)["anyOf"], {"type": "array", "items": {"type": "string"}}]
}
_decision_result_schema["properties"]["held_reps"] = {
    "type": "array",
    "items": _capacitor_closed_object(
        ("rep_email", "reasons", "released"),
        overrides={
            "rep_email": {"type": "string"},
            "reasons": {
                "type": "array",
                "items": _capacitor_closed_object(
                    ("code", "observed", "threshold"),
                    overrides={
                        "code": {"type": "string"},
                        "observed": _HELD_REASON_VALUE_SCHEMA,
                        "threshold": _HELD_REASON_VALUE_SCHEMA,
                    },
                ),
            },
            "released": {"type": "boolean"},
        },
    ),
}
# spec B5: the roll-up check, with each rep's deviation from the team target
_decision_result_schema["properties"]["target_rollup"] = {
    "type": "object",
    "required": ["state", "reps"],
    "properties": {
        "organization_target_ce": _NULLABLE_STRING_SCHEMA,
        "rep_target_sum_ce": {"type": "string"},
        "deviation_percent": _NULLABLE_STRING_SCHEMA,
        "state": {"type": "string"},
        "warning_percent": {"type": "string"},
        "confirm_percent": {"type": "string"},
        "reps": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["rep_email", "deviation_percent", "level"],
                "properties": {
                    "rep_email": {"type": "string"},
                    "deviation_percent": {"type": "number"},
                    "level": {"type": "string", "enum": ["ok", "warn", "confirm"]},
                },
                "additionalProperties": False,
            },
        },
    },
    "additionalProperties": False,
}
_decision_result_schema["properties"]["review_scope"] = {
    "type": "string",
    "enum": ["rep", "run"],
}
ACTION_DECLARATIONS["capacitor.capacity_decision.read"][
    "result_schema"
] = _decision_result_schema

_ordered_inventory_item_schema = {
    "type": "object",
    "required": ["candidate_id", "queue_position", "created_at"],
    "properties": {
        "candidate_id": dict(_LANES_UUID_SCHEMA),
        "queue_position": {"type": "integer", "minimum": 0},
        "created_at": {"type": "string"},
    },
    "additionalProperties": False,
}
_inventory_schema = {
    "type": "object",
    "required": [
        "authority",
        "available_count",
        "ordered_items",
        "order_by",
        "complete",
        "next_cursor",
    ],
    "properties": {
        "authority": {
            "type": "string",
            "enum": ["persisted_candidate_queue", "eligible_supply_snapshot"],
        },
        "available_count": _nullable_nonnegative_integer_schema,
        "ordered_items": {"type": "array", "items": _ordered_inventory_item_schema},
        "order_by": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 3,
        },
        "complete": {"type": "boolean"},
        "next_cursor": _nullable_string_schema,
    },
    "additionalProperties": False,
}
_source_freshness_schema = {
    "type": "object",
    "required": [
        "status",
        "source_as_of",
        "evaluated_at",
        "freshness_slo_seconds",
        "policy_fingerprint",
        "blocker_code",
        "eligible_account_count",
        "eligible_contact_count",
    ],
    "properties": {
        "status": {"type": "string", "enum": ["fresh", "stale", "unknown", "failed"]},
        "source_as_of": _nullable_string_schema,
        "evaluated_at": _nullable_string_schema,
        "freshness_slo_seconds": _nullable_nonnegative_integer_schema,
        "policy_fingerprint": {"type": "string", "maxLength": 64},
        "blocker_code": {"type": "string", "maxLength": 160},
        "eligible_account_count": _nullable_nonnegative_integer_schema,
        "eligible_contact_count": _nullable_nonnegative_integer_schema,
    },
    "additionalProperties": False,
}
_lane_counts_schema = {
    "type": "object",
    "required": [
        "pending_review",
        "approved_pending_effect",
        "materialized_total",
        "enrolled_total",
    ],
    "properties": {
        field: {"type": "integer", "minimum": 0}
        for field in (
            "pending_review",
            "approved_pending_effect",
            "materialized_total",
            "enrolled_total",
        )
    },
    "additionalProperties": False,
}
_latest_refill_run_schema = _nullable_closed_object(
    {
        "run_id": dict(_LANES_UUID_SCHEMA),
        "status": {"type": "string"},
        "contacts_selected": {"type": "integer", "minimum": 0},
        "contacts_enrolled": {"type": "integer", "minimum": 0},
        "started_at": _nullable_string_schema,
        "completed_at": _nullable_string_schema,
    },
    required=(
        "run_id",
        "status",
        "contacts_selected",
        "contacts_enrolled",
        "started_at",
        "completed_at",
    ),
)
_lane_row_fields = (
    "id",
    "lane_id",
    "sequence_id",
    "sequence_name",
    "name",
    "sequence_status",
    "sequence_priority_rank",
    "owner_email",
    "owner_role",
    "sender_source",
    "enabled",
    "review_mode",
    "lane_type",
    "policy_enabled",
    "policy_target_active_accounts",
    "target_active_accounts",
    "contacts_per_account",
    "bucket_size",
    "active_contact_count",
    "min_unit_count",
    "max_unit_count",
    "sort_order",
    "priority_rank",
    "workspace_id",
    "workstream_id",
    "filter_catalog_id",
    "filter_catalog_version",
    "filter_catalog_digest",
    "source_constraints",
    "reviewer_assignments",
    "active_account_count",
    "active_enrollment_count",
    "pending_review_contact_count",
    "accepted_contact_count",
    "rejected_contact_count",
    "latest_run_id",
    "latest_run_status",
    "latest_run_gap",
    "latest_run_contacts_selected",
    "inventory",
    "source_freshness",
    "counts",
    "latest_run",
    "state",
    "state_tone",
    "next_action",
    "created_at",
    "updated_at",
    "retired_at",
    "supply_health",
    "needs_attention",
    "attention_reasons",
    "status",
    "needs_action",
    "needs_action_reasons",
    "metrics",
)
_lane_scalar_schema = _scalar_or_array_schema()
_lane_row_schema = {
    "type": "object",
    "properties": {field: _lane_scalar_schema for field in _lane_row_fields},
    "required": list(_lane_row_fields),
    "additionalProperties": False,
}
_lane_row_schema["properties"].update(
    {
        # the lane's own Lane Contract owner property and re-entry cooldown (null: the
        # contract's default). Optional, so a row producer without them still validates.
        "crm_owner_field": {"anyOf": [{"type": "null"}, {"type": "string", "maxLength": 120}]},
        "reentry_cooldown_days": {
            "anyOf": [{"type": "null"}, {"type": "integer", "minimum": 1, "maximum": 365}]
        },
        "inventory": _inventory_schema,
        "source_freshness": _source_freshness_schema,
        "counts": _lane_counts_schema,
        "latest_run": _latest_refill_run_schema,
        "supply_health": _explicit_map_schema("supply_health"),
        "source_constraints": _explicit_map_schema("source_constraints"),
        "reviewer_assignments": {
            "type": "array",
            "items": _bounded_json_map_schema(depth=1),
        },
        # A lane's numbers, defined once (lanes/contract_lane_metrics.py). The
        # ranked status list is pinned as `_LANE_STATUS_KEYS` at the top of this
        # module and held to that module's `STATUS_KEYS` by
        # command_center.tests.test_lane_metrics_catalog_schema, so a new status
        # is still a contract edit here too.
        # `metrics` is null for a lane with no active contract: it has no numbers to show.
        "status": {"type": "string", "enum": list(_LANE_STATUS_KEYS)},
        "needs_action": {"type": "boolean"},
        "needs_action_reasons": {
            "type": "array",
            "items": {"type": "string", "maxLength": 64},
        },
        "metrics": {"anyOf": [{"type": "null"}, _bounded_json_map_schema(depth=5)]},
    }
)
ACTION_DECLARATIONS["lanes_refill.refill_supply.read"]["result_schema"]["properties"][
    "lanes"
] = {
    "type": "array",
    "items": _lane_row_schema,
}
# The supply read pages its lanes (Part 08). Both cursor fields are bounded strings, not the
# generic bounded value: `cursor` is the signed opaque token `paginate_rows` minted, so a
# mistyped one is refused at the door instead of reaching the signer, and `limit` is the
# integer the read clamps — an unbounded value would reach `int(payload[...])` and fail as a
# server error rather than a validation refusal. Neither cursor field carries a minLength: the
# empty string is the whole point of the pair, meaning "the first page" in the request and
# "there are no more pages" in the result, and the handler already normalizes it that way. The
# field stays out of `result_required` too — the token is additive, and a producer that answers
# the first page without it is still a valid result.
ACTION_DECLARATIONS["lanes_refill.refill_supply.read"]["request_schema"]["properties"].update(
    {
        "cursor": {"type": "string", "maxLength": 2048},
        "limit": {"type": "integer", "minimum": 1, "maximum": 250},
    }
)
ACTION_DECLARATIONS["lanes_refill.refill_supply.read"]["result_schema"]["properties"][
    "next_cursor"
] = {"type": "string", "maxLength": 2048}
_lane_attention_summary_schema = {
    "type": "object",
    "required": [
        "id",
        "sequence_name",
        "owner_email",
        "state",
        "state_tone",
        "next_action",
    ],
    "properties": {
        "id": {"type": "string"},
        # null for a lane that feeds no sequence
        "sequence_name": _nullable_string_schema,
        "owner_email": {"type": "string"},
        "state": {
            "type": "string",
            "enum": ["disabled", "review", "below_target", "healthy"],
        },
        "state_tone": {"type": "string"},
        "next_action": {"type": "string"},
    },
    "additionalProperties": False,
}
ACTION_DECLARATIONS["lanes_refill.refill_supply.read"]["result_schema"]["properties"][
    "attention"
] = {
    "type": "array",
    "items": {"anyOf": [_lane_row_schema, _lane_attention_summary_schema]},
}

# THE OPERATOR ACTIONS SERVE THE SAME ROW, SO THEY GET THE SAME SCHEMA.
#
# ``refill_supply.read`` above and the two operator actions here all project
# lane rows through ONE producer, ``project_lane_rows``. Only the first was
# declared against ``_lane_row_schema``; the operator actions fell back to the
# generic ``_bounded_value_schema``, whose object branch admits a scalar or an
# array of scalars per field and nothing else. The row's nested ``inventory``,
# ``source_freshness`` and ``latest_run`` maps therefore matched no branch and
# every populated Lanes read failed with ``$.results: does not satisfy anyOf``.
# An EMPTY result set satisfied the array branch, so the refusal looked
# role-specific: it reached only actors who could see at least one lane.
#
# ADDITIVE, NOT A REPLACEMENT. ``operator_workspace.read`` multiplexes six
# operations over one ``results`` key -- ``list`` returns lane rows, while
# ``owner_options``, ``runs``, ``candidates`` and ``history`` return their own
# flat shapes. Offering the lane row ALONGSIDE the pre-existing branch is what
# keeps those four reads working; narrowing ``results`` to lane rows alone
# would refuse them. ``attention`` carries full lane rows from ``list_lanes``
# and the summary shape from the Home alias, so it accepts both.
for _lanes_row_action in (
    "lanes_refill.operator_workspace.read",
    "lanes_refill.operator_configuration.write",
):
    _lanes_row_properties = ACTION_DECLARATIONS[_lanes_row_action]["result_schema"]["properties"]
    for _lanes_row_collection in ("results", "attention"):
        if _lanes_row_collection not in _lanes_row_properties:
            continue
        _lanes_row_properties[_lanes_row_collection] = {
            "anyOf": [
                {
                    "type": "array",
                    "items": {"anyOf": [_lane_row_schema, _lane_attention_summary_schema]},
                },
                _lanes_row_properties[_lanes_row_collection],
            ]
        }
    if "lane" in _lanes_row_properties:
        _lanes_row_properties["lane"] = {"anyOf": [_lane_row_schema, _lanes_row_properties["lane"]]}

# A LANE SAVE ANSWERS WITH WHAT IT SAVED. ``configure_lane`` returns the lane row plus the
# lane's Lane Contract fields (lanes/contract_lane_config.CONTRACT_LANE_FIELDS), which the row
# itself does not carry: without them a caller reading its own save back saw no filters.
# Only this action's ``lane`` takes them, and they stay optional, so the row is unchanged.
_configured_lane_schema = deepcopy(_lane_row_schema)
_configured_lane_schema["properties"].update(
    {
        "name": {"type": "string", "maxLength": 120},
        "filters": _bounded_json_map_schema(depth=2),
        "guard_overrides": _bounded_json_map_schema(depth=1),
        "cooldown_minutes": {"anyOf": [{"type": "null"}, {"type": "integer", "minimum": 0}]},
        "recent_runs_shown": {"anyOf": [{"type": "null"}, {"type": "integer", "minimum": 1}]},
        "crm_owner_field": {"anyOf": [{"type": "null"}, {"type": "string", "maxLength": 120}]},
        "reentry_cooldown_days": {
            "anyOf": [{"type": "null"}, {"type": "integer", "minimum": 1, "maximum": 365}]
        },
    }
)
_configuration_result = ACTION_DECLARATIONS["lanes_refill.operator_configuration.write"][
    "result_schema"
]["properties"]
_configuration_result["lane"] = {"anyOf": [_configured_lane_schema, _configuration_result["lane"]]}

# THE LANES LIST'S CHIP COUNTS. ``list_lanes`` answers, beside its page, how many lanes each
# state filter keeps over the rows every other filter keeps, so one read serves every chip.
# Closed on exactly the list's state filters (operator_service.LANE_STATE_FILTERS) plus all.
_lane_state_count_keys = ("all", "attention", "below_target", "disabled", "healthy", "review")
ACTION_DECLARATIONS["lanes_refill.operator_workspace.read"]["result_schema"]["properties"][
    "state_counts"
] = {
    "type": "object",
    "properties": {key: {"type": "integer", "minimum": 0} for key in _lane_state_count_keys},
    "required": list(_lane_state_count_keys),
    "additionalProperties": False,
}

# THE READINESS SUMMARY ROW IS A CLOSED NINE-KEY PROJECTION OF THE LANE ROW.
#
# ``operator_workspace.read`` with ``operation: "readiness_summary"`` returns
# every non-retired visible lane in one call under ``rows``. Each row carries
# only the nine keys below, and each property schema IS the ``_lane_row_schema``
# property schema, so the compact row and the full row cannot drift. The array
# has no ``maxItems``: the summary has no pages by design.
#
# ACTION-LOCAL. Two actions use the field name ``rows`` for different shapes,
# so this goes through ``ACTION_DECLARATIONS[action]`` and never through
# ``_explicit_map_schema`` or the global map-field sets.
_lane_readiness_summary_row_fields = (
    "lane_id",
    "sequence_name",
    "sequence_status",
    "owner_email",
    "active_account_count",
    "target_active_accounts",
    "pending_review_contact_count",
    "state",
    "next_action",
)
_lane_readiness_summary_row_schema = {
    "type": "object",
    "properties": {
        field: _lane_row_schema["properties"][field] for field in _lane_readiness_summary_row_fields
    },
    "required": list(_lane_readiness_summary_row_fields),
    "additionalProperties": False,
}
ACTION_DECLARATIONS["lanes_refill.operator_workspace.read"]["result_schema"]["properties"][
    "rows"
] = {
    "type": "array",
    "items": _lane_readiness_summary_row_schema,
}

# THE LANE ATTENTION READ IS A TYPED, BOUNDED PROJECTION OF THE LANE ROWS.
#
# ``lanes_refill.lane_attention.read`` answers "which lanes need attention?" in
# one call: the totals over every visible lane, and only the lanes the one
# attention rule flags (``command_center_read_model.attention_rows``), cut at
# ``limit``. Its request and result schemas are Pydantic models
# (``lanes/attention_contracts.py``) whose checked-in projection is the file
# below, so this catalog stays importable without Pydantic in the
# dependency-light Factory gate. The parity test in
# backend/tests/test_command_center_capability_contracts.py asserts the
# projection equals the model-generated, $ref-expanded schemas exactly.
_LANE_ATTENTION_SCHEMAS = json.loads(
    (Path(__file__).with_name("lane_attention_capability_schemas.json")).read_text(
        encoding="utf-8"
    )
)
ACTION_DECLARATIONS["lanes_refill.lane_attention.read"]["request_schema"] = deepcopy(
    _LANE_ATTENTION_SCHEMAS["lane_attention_read_v1_request"]
)
ACTION_DECLARATIONS["lanes_refill.lane_attention.read"]["result_schema"] = deepcopy(
    _LANE_ATTENTION_SCHEMAS["lane_attention_read_v1_result"]
)

# LANE CONTRACT VERSIONS ARE ACTION-LOCAL SHAPES.
#
# A Lane Contract is one tenant's whole configuration as a JSON document whose
# own vocabulary (lanes/contract/vocabulary.py) is the closed inventory, and
# hydration refuses anything outside it with the path. The door therefore
# bounds the document's depth, not its keys: the reference contracts reach six
# object levels, and depth=9 leaves room for nested rule conditions. Every other
# field on both actions is a closed object. None of this touches
# _explicit_map_schema, _JSON_MAP_FIELDS, or _bounded_value_schema.
_lane_contract_checksum_schema = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
_lane_contract_status_schema = {
    "type": "string",
    "enum": ["draft", "shadowed", "active", "retired"],
}
_lane_contract_nullable_text = {"anyOf": [{"type": "null"}, {"type": "string"}]}
_lane_contract_summary_fields = {
    "version": {"type": "integer", "minimum": 1},
    "status": _lane_contract_status_schema,
    "checksum": _lane_contract_checksum_schema,
    "rule_set_checksum": _lane_contract_checksum_schema,
    "schema_version": {"type": "string", "maxLength": 32},
    "change_note": {"type": "string"},
    "created_at": {"type": "string"},
    "activated_at": _lane_contract_nullable_text,
}
_lane_contract_summary_schema = {
    "type": "object",
    "properties": dict(_lane_contract_summary_fields),
    "required": list(_lane_contract_summary_fields),
    "additionalProperties": False,
}
_lane_contract_document_schema = _bounded_json_map_schema(depth=9)
_lane_contract_detail_schema = {
    "type": "object",
    "properties": {**_lane_contract_summary_fields, "content": _lane_contract_document_schema},
    "required": [*_lane_contract_summary_fields, "content"],
    "additionalProperties": False,
}
_lane_contract_count_map = {"type": "object", "additionalProperties": {"type": "integer"}}
_lane_contract_report_fields = {
    "contract_checksum": _lane_contract_checksum_schema,
    "baseline_version": {"anyOf": [{"type": "null"}, {"type": "integer", "minimum": 1}]},
    "baseline_checksum": {"type": "string", "maxLength": 64},
    "rows_evaluated": {"type": "integer", "minimum": 0},
    "would_admit": {"type": "integer", "minimum": 0},
    "would_block": {"type": "integer", "minimum": 0},
    "changed_total": {"type": "integer", "minimum": 0},
    "state_counts": _lane_contract_count_map,
    "per_rule": _bounded_json_map_schema(depth=2),
    "lane_impact": {"type": "array", "items": _bounded_json_map_schema(depth=2)},
    "created_at": {"type": "string"},
}
_lane_contract_report_schema = {
    "anyOf": [
        {"type": "null"},
        {
            "type": "object",
            "properties": _lane_contract_report_fields,
            "required": list(_lane_contract_report_fields),
            "additionalProperties": False,
        },
    ]
}
# What a stored version's first live CRM write said about its field mapping
# (lanes/contract_crm_readback.py `describe_version`): a closed object whose `text` is the
# plain-words line an operator reads. Names only, never a field value.
_lane_contract_mapping_check_fields = {
    "status": {"type": "string", "enum": ["not_checked", "verified", "failed", "unverifiable"]},
    "verified": {"type": "boolean"},
    "blocked": {"type": "boolean"},
    "reason": {"type": "string", "maxLength": 64},
    "checked_at": _lane_contract_nullable_text,
    "version": {"anyOf": [{"type": "null"}, {"type": "integer", "minimum": 1}]},
    "fields_checked": {"type": "integer", "minimum": 0},
    "fields_landed": {"type": "integer", "minimum": 0},
    "not_landed": {"type": "array", "items": {"type": "string"}},
    "not_sent": {"type": "array", "items": {"type": "string"}},
    "text": {"type": "string"},
}
_lane_contract_diagnostic_fields = {
    "version": {"type": "integer", "minimum": 1},
    "status": _lane_contract_status_schema,
    "checksum": _lane_contract_checksum_schema,
    "hydrates": {"type": "boolean"},
    "error": {"type": "string"},
    "crm_mapping": {
        "type": "object",
        "properties": dict(_lane_contract_mapping_check_fields),
        "required": list(_lane_contract_mapping_check_fields),
        "additionalProperties": False,
    },
}
_lane_contract_secret_fields = {
    "name": {"type": "string", "maxLength": 255},
    "purpose": {"type": "string", "maxLength": 64},
    "declared": {"type": "boolean"},
    "resolves": {"type": "boolean"},
    "resolved_from": {"type": "string", "maxLength": 255},
}


def _lane_contract_rows(fields: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": dict(fields),
            "required": list(fields),
            "additionalProperties": False,
        },
    }


# a probe's verdict rides only on an explicit probe request, so it is the one optional field
_lane_contract_secret_audit_schema = _lane_contract_rows(_lane_contract_secret_fields)
_lane_contract_secret_audit_schema["items"]["properties"]["probe"] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "bad", "skipped"]},
        "detail": {"type": "string", "maxLength": 200},
    },
    "required": ["status", "detail"],
    "additionalProperties": False,
}

_lane_contract_version_schema = {"type": "integer", "minimum": 1}
_lane_contract_nullable_version = {"anyOf": [{"type": "null"}, _lane_contract_version_schema]}
ACTION_DECLARATIONS["lanes_refill.lane_contract.read"]["request_schema"]["properties"].update(
    {
        "version": dict(_lane_contract_version_schema),
        # the console's design-time reads: a document to check, rows to profile, a source
        # binding to sample, CRM objects to describe, and the supply page's facets
        "content": _lane_contract_document_schema,
        "sample": {
            "anyOf": [
                {"type": "string", "maxLength": 2_000_000},
                {"type": "array", "maxItems": 500, "items": _bounded_json_map_schema(depth=3)},
                _bounded_json_map_schema(depth=4),
            ]
        },
        "binding": _bounded_json_map_schema(depth=2),
        "objects": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 80}},
        "refresh": {"type": "boolean"},
        "probe": {"type": "boolean"},
        "state": {"type": "string", "maxLength": 32},
        "tier": {"type": "string", "maxLength": 8},
        "reason": {"type": "string", "maxLength": 120},
        "q": {"type": "string", "maxLength": 200},
        "page": {"type": "integer", "minimum": 1},
        "lane_id": dict(_LANES_UUID_SCHEMA),
        "facet": {"type": "string", "maxLength": 16},
        "run_id": dict(_LANES_UUID_SCHEMA),
        # the lane page's recent runs, a few at a time; the record caps it at its own page
        "page_size": {"type": "integer", "minimum": 1, "maximum": 25},
        # the run record's Stopped-at filter: a chain step name
        "stopped_at": {"type": "string", "maxLength": 40},
        "sequence_id": dict(_LANES_UUID_SCHEMA),
    }
)
ACTION_DECLARATIONS["lanes_refill.lane_contract.read"]["result_schema"]["properties"].update(
    {
        "contract": {"anyOf": [{"type": "null"}, _lane_contract_detail_schema]},
        "versions": {"type": "array", "items": _lane_contract_summary_schema},
        "diagnostics": _lane_contract_rows(_lane_contract_diagnostic_fields),
        "secret_audit": _lane_contract_secret_audit_schema,
        "refusals": {"type": "array", "items": {"type": "string"}},
        "shadow_report": _lane_contract_report_schema,
        "projection": _bounded_json_map_schema(depth=4),
        "overview": _bounded_json_map_schema(depth=5),
        "capabilities": _bounded_json_map_schema(depth=3),
        "preflight": _bounded_json_map_schema(depth=3),
        "scaffold": _bounded_json_map_schema(depth=10),
        "crm_properties": _bounded_json_map_schema(depth=4),
        "supply": _bounded_json_map_schema(depth=4),
        "lane_editor": _bounded_json_map_schema(depth=4),
        "lane_board": _bounded_json_map_schema(depth=7),
        "lane_runs": _bounded_json_map_schema(depth=6),
        "tenant_relations": _bounded_json_map_schema(depth=4),
    }
)
ACTION_DECLARATIONS["lanes_refill.lane_contract.write"]["request_schema"]["properties"].update(
    {
        "version": dict(_lane_contract_version_schema),
        "content": _lane_contract_document_schema,
        "change_note": {"type": "string", "maxLength": 2000},
        "full": {"type": "boolean"},
        "candidate_id": dict(_LANES_UUID_SCHEMA),
        "email": {"type": "string", "maxLength": 254},
        "outcome": {"type": "string", "minLength": 1, "maxLength": 120},
        "lane_id": dict(_LANES_UUID_SCHEMA),
        "force": {"type": "boolean"},
        "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 255},
    }
)
ACTION_DECLARATIONS["lanes_refill.lane_contract.write"]["result_schema"]["properties"].update(
    {
        "contract": {"anyOf": [{"type": "null"}, _lane_contract_summary_schema]},
        "previous_version": _lane_contract_nullable_version,
        "discarded_version": _lane_contract_nullable_version,
        "shadow_report": _lane_contract_report_schema,
        "promotion": _bounded_json_map_schema(depth=3),
        "disposition": _bounded_json_map_schema(depth=4),
        "run": _bounded_json_map_schema(depth=4),
        "candidate": _bounded_json_map_schema(depth=3),
    }
)

# ``research_tables.readiness_supply.read`` serves two shapes. The call without
# an operation keeps its ``records`` and ``status_counts`` envelope, and an empty
# ``status`` still means every status for that call. ``operation: "list_rows"``
# returns deduplicated readiness rows in fixed pages of 25 with a signed
# ``cursor``. The handler refuses an empty ``status`` for ``list_rows``.
_research_readiness_statuses = ["ready", "blocked", "needs_review"]
_research_readiness_request = ACTION_DECLARATIONS["research_tables.readiness_supply.read"][
    "request_schema"
]["properties"]
_research_readiness_request.update(
    {
        "operation": {"type": "string", "enum": ["list_rows"]},
        "status": {"type": "string", "enum": [*_research_readiness_statuses, ""]},
        "cursor": {"type": "string", "maxLength": 2048},
    }
)
_research_readiness_row_schema = {
    "type": "object",
    "properties": {
        "record_id": {"type": "string", "maxLength": 64},
        "contact_name": _nullable_string_schema,
        "company_name": _nullable_string_schema,
        "status": {"type": "string", "enum": list(_research_readiness_statuses)},
        "reason_codes": {"type": "array", "items": {"type": "string"}},
        "reason_labels": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "record_id",
        "contact_name",
        "company_name",
        "status",
        "reason_codes",
        "reason_labels",
    ],
    "additionalProperties": False,
}
_research_readiness_result = ACTION_DECLARATIONS["research_tables.readiness_supply.read"][
    "result_schema"
]["properties"]
_research_readiness_result.update(
    {
        "operation": {"type": "string", "enum": ["list_rows"]},
        "rows": {
            "type": "array",
            "maxItems": 25,
            "items": _research_readiness_row_schema,
        },
        "row_count": {"type": "integer", "minimum": 0},
        "raw_record_count": {"type": "integer", "minimum": 0},
        "next_cursor": _nullable_string_schema,
    }
)

_apply_result_item_schema = {
    "type": "object",
    "properties": {
        "recommendation_id": {"type": "string", "maxLength": 64},
        "lane_id": {"type": "string", "maxLength": 64},
        "sequence_id": {"type": "string", "maxLength": 64},
        "rep_email": {"type": "string", "maxLength": 254},
        "requested_count": {"type": "integer", "minimum": 0},
        "recommended_new_enrollments": {"type": "integer", "minimum": 0},
        "capability_receipt_id": {"type": "string", "maxLength": 64},
        "refill_run_id": {"type": "string", "maxLength": 64},
        "contacts_selected": {"type": "integer", "minimum": 0},
        "contacts_enrolled": {"type": "integer", "minimum": 0},
        "shortfall": {"type": "integer", "minimum": 0},
        "status": {"type": "string"},
        "reason": {"type": "string"},
        "capacity_remaining": _nullable_nonnegative_integer_schema,
        "replayed": {"type": "boolean"},
        "payload": _bounded_json_map_schema(depth=3),
        "error": {"type": "string", "maxLength": 500},
    },
    "required": [
        "recommendation_id",
        "lane_id",
        "sequence_id",
        "rep_email",
        "requested_count",
        "recommended_new_enrollments",
        "capability_receipt_id",
        "refill_run_id",
        "contacts_selected",
        "contacts_enrolled",
        "shortfall",
        "status",
        "reason",
        "capacity_remaining",
        "replayed",
        "payload",
        "error",
    ],
    "additionalProperties": False,
}
ACTION_DECLARATIONS["lanes_refill.refill_allocation.apply"]["result_schema"][
    "properties"
]["results"] = {"type": "array", "items": _apply_result_item_schema}
_allocation_action = ACTION_DECLARATIONS["lanes_refill.refill_allocation.apply"]
_allocation_action["request_schema"]["required"] = [
    "operation",
    "run_id",
    "recommendation_ids",
    "capacity_requested",
]
_allocation_action["request_schema"]["properties"].update(
    {
        "run_id": dict(_LANES_UUID_SCHEMA),
        "recommendation_ids": {
            "type": "array",
            "minItems": 1,
            "uniqueItems": True,
            "items": dict(_LANES_UUID_SCHEMA),
        },
    }
)
_allocation_action["result_schema"]["required"] = [
    "organization_id",
    "applied",
    "reason",
    "run_id",
    "selected_recommendation_ids",
    "local_date",
    "recommendation_count",
    "capacity_requested",
    "capacity_remaining",
    "results",
    "completed_at",
    "capability_action",
]
_allocation_action["result_schema"]["properties"].update(
    {
        "organization_id": dict(_LANES_UUID_SCHEMA),
        "run_id": dict(_LANES_UUID_SCHEMA),
        "selected_recommendation_ids": {
            "type": "array",
            "minItems": 1,
            "uniqueItems": True,
            "items": dict(_LANES_UUID_SCHEMA),
        },
        "capacity_remaining": _nullable_nonnegative_integer_schema,
    }
)
_promotion_request_schema = ACTION_DECLARATIONS[
    "research_tables.research_promotion_proposal.write"
]["request_schema"]
_promotion_request_schema["properties"]["campaign_id"] = dict(_PROMOTION_UUID_SCHEMA)
_promotion_request_schema["properties"]["run_id"] = dict(_PROMOTION_UUID_SCHEMA)

_shortage_action_key = "research_tables.research_shortage_replenishment.write"
_shortage_v1 = deepcopy(ACTION_DECLARATIONS[_shortage_action_key])
_shortage_v1["version"] = 1
_shortage_v2 = ACTION_DECLARATIONS[_shortage_action_key]
_shortage_v2["version"] = 2
_shortage_v2["request_schema"]["properties"].update(
    {
        "generation": {"type": "integer", "minimum": 1},
        "expected_generation": {"type": "integer", "minimum": 1},
        "expected_version": {"type": "integer", "minimum": 1},
        "remaining_account_count": {"type": "integer", "minimum": 0},
    }
)
_shortage_v2["request_schema"].setdefault("allOf", []).append(
    {
        "if": {
            "properties": {"operation": {"const": "update_demand"}},
            "required": ["operation"],
        },
        "then": {
            "required": [
                "episode_id",
                "remaining_account_count",
                "expected_generation",
                "expected_version",
            ]
        },
    }
)
_shortage_v2["result_schema"]["properties"].update(
    {
        "generation": {"type": "integer", "minimum": 1},
        "version": {"type": "integer", "minimum": 1},
        "remaining_account_count": {"type": "integer", "minimum": 0},
        "task_outbox_id": {"type": "string"},
        "progress": _bounded_json_map_schema(depth=4),
    }
)
_shortage_v2["result_schema"]["required"] = list(
    dict.fromkeys(
        [
            *_shortage_v2["result_schema"]["required"],
            "episode_id",
            "progress",
            "terminal_reason",
        ]
    )
)

# These actions changed scope in place before the action catalog supported more
# than one version. Keep both contracts explicit so callers select behavior by
# action identity, never by guessing from the request fields.
_promotion_v1 = deepcopy(
    ACTION_DECLARATIONS["research_tables.research_promotion_proposal.write"]
)
_promotion_v1["version"] = 1
_promotion_v1["request_schema"]["properties"].pop("campaign_id")
_promotion_v1["request_schema"]["properties"].pop("run_id")
_promotion_v1["request_schema"]["required"] = [
    "subject_id",
    "subject_type",
    "target",
]

_truth_v1 = deepcopy(
    ACTION_DECLARATIONS["research_tables.research_truth_explanation.read"]
)
_truth_v1["version"] = 1
_truth_request_schema = ACTION_DECLARATIONS[
    "research_tables.research_truth_explanation.read"
]["request_schema"]
_truth_request_schema["properties"].update(
    {
        "campaign_id": dict(_PROMOTION_UUID_SCHEMA),
        "run_id": dict(_PROMOTION_UUID_SCHEMA),
        "subject_id": {"type": "string", "minLength": 1},
        "subject_type": {"type": "string", "minLength": 1},
    }
)
_truth_request_schema["required"] = [
    "campaign_id",
    "run_id",
    "subject_id",
    "subject_type",
]

# Saved profiles are record readbacks, separate from accepted Research facts.
_readiness_action_key = "research_tables.readiness_supply.read"
_readiness_v1 = deepcopy(ACTION_DECLARATIONS[_readiness_action_key])
_readiness_v2 = ACTION_DECLARATIONS[_readiness_action_key]
_readiness_v2["version"] = 2


def _saved_profile_object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_saved_uuid = dict(_PROMOTION_UUID_SCHEMA)
_saved_timestamp = {
    "type": "string",
    "maxLength": 80,
    "pattern": (
        r"^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])T"
        r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]{1,6})?"
        r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
    ),
}
_saved_text = {"type": "string", "maxLength": 500}
_saved_record_refs = [
    "research_tables.ResearchReadinessRecord",
    "research_tables.ResearchAccountOutput",
    "research_tables.ResearchContactOutput",
]
_saved_citation_schema = _saved_profile_object(
    {
        "record_id": _saved_uuid,
        "campaign_id": _saved_uuid,
        "source_label": {"const": "Saved Research record"},
        "authority_ref": {"type": "string", "enum": _saved_record_refs},
        "saved_at": _saved_timestamp,
    }
)
_saved_observation_schema = _saved_profile_object(
    {
        "record_id": _saved_uuid,
        "authority_ref": {"type": "string", "enum": _saved_record_refs},
        "field_key": {
            "type": "string",
            "enum": [
                "company_name",
                "domain",
                "full_name",
                "title",
                "email",
                "phone",
                "linkedin_url",
                "saved_readiness_status",
            ],
        },
        "value": {"type": "string", "minLength": 1, "maxLength": 500},
        "saved_at": _saved_timestamp,
        "citation_ids": {
            "type": "array",
            "minItems": 1,
            "maxItems": 1,
            "items": _saved_uuid,
        },
    }
)
_saved_company_schema = _saved_profile_object(
    {
        "record_id": _saved_uuid,
        "company_name": _saved_text,
        "domain": _saved_text,
        "phone": _saved_text,
        "created_at": _saved_timestamp,
        "updated_at": _saved_timestamp,
    }
)
_saved_contact_schema = _saved_profile_object(
    {
        "record_id": _saved_uuid,
        **{key: _saved_text for key in ["full_name", "title", "email", "phone"]},
        "linkedin_url": {
            "anyOf": [
                {"const": ""},
                {
                    "type": "string",
                    "maxLength": 500,
                    "pattern": r"^https?://[^/@?#]+(?:/[^?#]*)?$",
                },
            ]
        },
        "created_at": _saved_timestamp,
        "updated_at": _saved_timestamp,
    }
)
_saved_truth_selector_schema = _saved_profile_object(
    {
        "campaign_id": _saved_uuid,
        "run_id": _saved_uuid,
        "verdict_id": _saved_uuid,
        "subject_type": {"type": "string", "enum": ["company", "research_account"]},
        "subject_id": {"type": "string", "minLength": 1, "maxLength": 255},
    }
)
_saved_profile_schema = _saved_profile_object(
    {
        "record_id": _saved_uuid,
        "campaign_id": _saved_uuid,
        "company": _saved_company_schema,
        "contact": {"anyOf": [{"type": "null"}, _saved_contact_schema]},
        "saved_readiness_status": {
            "type": "string",
            "enum": _research_readiness_statuses,
        },
        "created_at": _saved_timestamp,
        "updated_at": _saved_timestamp,
        "ready_at": {"anyOf": [{"type": "null"}, _saved_timestamp]},
        "source_evidence": {
            "type": "array",
            "maxItems": 12,
            "items": _saved_profile_object(
                {
                    "source_label": {"type": "string", "maxLength": 160},
                    "source_locator": {
                        "type": "string",
                        "maxLength": 500,
                        "pattern": r"^https?://[^/@?#]+(?:/[^?#]*)?$",
                    },
                }
            ),
        },
        "truth_selector": {"anyOf": [{"type": "null"}, _saved_truth_selector_schema]},
        "truth_selector_reason": {"type": "string", "maxLength": 160},
    }
)
_saved_answer_schema = _saved_profile_object(
    {
        "schema_version": {"const": "research.cited_answer.v1"},
        "answer_kind": {"const": "saved_research_profile"},
        "campaign_id": _saved_uuid,
        "record_id": _saved_uuid,
        "as_of": _saved_timestamp,
        "saved_observations": {
            "type": "array",
            "minItems": 1,
            "maxItems": 12,
            "items": _saved_observation_schema,
        },
        "reason_codes": {
            "type": "array",
            "maxItems": 12,
            "items": {"type": "string", "maxLength": 160},
        },
    }
)
_saved_profile_result_schema = _saved_profile_object(
    {
        "operation": {"const": "read_profile"},
        "disposition": {"const": "saved_profile"},
        "schema_version": {"const": "research.cited_answer.v1"},
        "profile": _saved_profile_schema,
        "artifact": _saved_answer_schema,
        "citations": {
            "type": "array",
            "minItems": 2,
            "maxItems": 3,
            "items": _saved_citation_schema,
        },
    }
)
_saved_selection_result_schema = _saved_profile_object(
    {
        "operation": {"const": "read_profile"},
        "disposition": {"const": "needs_selection"},
        "campaign_id": _saved_uuid,
        "candidates": {
            "type": "array",
            "minItems": 2,
            "maxItems": 25,
            "items": _saved_profile_object(
                {
                    "record_id": _saved_uuid,
                    "company_name": _saved_text,
                    "contact_name": _saved_text,
                }
            ),
        },
    }
)
_readiness_v2["request_schema"] = _closed_union_object(
    {
        "oneOf": [
            deepcopy(_readiness_v1["request_schema"]),
            {
                "type": "object",
                "properties": {
                    "operation": {"const": "read_profile"},
                    "campaign_id": _saved_uuid,
                    "ids": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 1,
                        "items": _saved_uuid,
                    },
                },
                "required": ["operation", "campaign_id"],
                "additionalProperties": False,
            },
        ]
    }
)
_readiness_v2["result_schema"] = _closed_union_object(
    {
        "oneOf": [
            deepcopy(_readiness_v1["result_schema"]),
            _saved_profile_result_schema,
            _saved_selection_result_schema,
        ]
    }
)

VERSIONED_ACTION_DECLARATIONS: dict[tuple[str, int], dict[str, Any]] = {
    (_readiness_action_key, 1): _readiness_v1,
    (_shortage_action_key, 1): _shortage_v1,
    ("research_tables.research_promotion_proposal.write", 1): _promotion_v1,
    ("research_tables.research_truth_explanation.read", 1): _truth_v1,
    ("sequence_builder.sequence_draft_management.read", 1): _sequence_draft_read_v1,
    ("sequence_builder.sequence_draft_management.write", 1): _sequence_draft_write_v1,
    ("sequence_builder.sequence_draft_management.write", 2): _sequence_draft_write_v2,
}

from .generated_capability_catalog import GENERATED_ACTION_DECLARATIONS  # noqa: E402

_generated_collisions = set(ACTION_DECLARATIONS) & set(GENERATED_ACTION_DECLARATIONS)
if _generated_collisions:
    raise ValueError(
        "generated capability action declarations collide with static authorities: "
        + ", ".join(sorted(_generated_collisions))
    )
ACTION_DECLARATIONS.update(GENERATED_ACTION_DECLARATIONS)

# Quotes has graduated from the generated record summary to an identity-bearing read.
ACTION_DECLARATIONS["quotes.quotes_records.read"] = deepcopy(
    ACTION_DECLARATIONS["quotes.quotes_records.read"]
)
ACTION_DECLARATIONS["quotes.quotes_records.read"]["result_schema"]["properties"]["results"][
    "items"
]["properties"]["crm_deal_id"] = {"type": "string"}
ACTION_DECLARATIONS["quotes.quotes_records.read"]["request_schema"]["properties"][
    "crm_deal_ids"
] = {
    "type": "array",
    "maxItems": 20,
    "uniqueItems": True,
    "items": {"type": "string", "minLength": 1, "maxLength": 120},
}

# Collaborative brief v1 and explicit accepted-brief save v4. Earlier versions
# keep their complete schemas, including the sender-policy and lifecycle fields.
# The rendered, fully-inlined brief schemas are a checked-in JSON projection so
# this catalog stays importable without Pydantic in the dependency-light Factory
# gate. The Pydantic models remain the authority; the parity test in
# backend/tests/test_command_center_capability_contracts.py asserts this file
# equals the model-generated, $ref-expanded schemas exactly.
_BRIEF_SCHEMAS = json.loads(
    (Path(__file__).with_name("brief_capability_schemas.json")).read_text(
        encoding="utf-8"
    )
)


def _inline_brief_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """The capability validator supports inline JSON Schema, not $ref lookup."""
    definitions = schema.get("$defs", {})

    def expand(value: Any) -> Any:
        if isinstance(value, list):
            return [expand(item) for item in value]
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            return expand(definitions[value["$ref"].rsplit("/", 1)[1]])
        return {key: expand(item) for key, item in value.items() if key not in {"$defs", "discriminator"}}

    return expand(schema)


_brief_write = _decl(_LOCAL)
_brief_write["error_schema"] = deepcopy(ERROR_SCHEMA)
# The brief adapters publish a Pydantic union, so these two schemas are rooted at
# a combinator. `_closed_union_object` keeps the combinator and adds the closed
# object envelope the capability contract requires; the projection itself stays
# exactly what the models generate, which the parity test in
# backend/tests/test_command_center_capability_contracts.py holds.
_brief_write["request_schema"] = _closed_union_object(
    _BRIEF_SCHEMAS["brief_command_v1_request"]
)
_brief_write["result_schema"] = _closed_union_object(
    _BRIEF_SCHEMAS["brief_write_result_v1_result"]
)
_brief_read = _decl(_READ)
_brief_read["error_schema"] = deepcopy(ERROR_SCHEMA)
_brief_read["request_schema"] = deepcopy(_BRIEF_SCHEMAS["brief_read_request_v1_request"])
_brief_read["result_schema"] = deepcopy(_BRIEF_SCHEMAS["collaborative_brief_state_v3_result"])
ACTION_DECLARATIONS["sequence_builder.brief_collaboration.write"] = _brief_write
ACTION_DECLARATIONS["sequence_builder.brief_collaboration.read"] = _brief_read

_draft_write_key = "sequence_builder.sequence_draft_management.write"
VERSIONED_ACTION_DECLARATIONS[(_draft_write_key, 3)] = deepcopy(ACTION_DECLARATIONS[_draft_write_key])
_collaborative_save = deepcopy(ACTION_DECLARATIONS[_draft_write_key])
_collaborative_save["version"] = 4
# The brief-first save returns the Builder readback (SequenceBuilderSerializer), and
# a preserved step carries its content binding there (SEQ3-280):
# sequence.steps[i].content_binding.source_binding.spans.<field> = {"start", "end"}.
# That span is five object levels below ``sequence``, while the loop above bounds
# ``sequence`` at depth 4 and so admits only four. The door therefore rejected its
# OWN readback for every preserved save -- HTTP 400 "result schema violation ...
# $.sequence.steps: does not satisfy anyOf" -- and Simple Mode "Build sequence"
# saved nothing. ``sequence.steps`` now also admits a list of depth-4 step maps,
# the depth bound this result already gives its top-level ``steps`` list (that list
# also caps its length at 100; this one, like the generic value before it, does not).
#
# THE WIDENING IS ACTION-LOCAL, VERSION-LOCAL AND ADDITIVE. ``steps`` keeps every
# shape the generic depth-4 value admitted and adds one: a list whose items are one
# level deeper. Every other key of ``sequence`` keeps its depth-4 bound, and
# versions 1-3 and every request schema keep their exact shape (version 3 cannot
# return a preserved step: a collaborative sequence refuses a version-3 save).
_v4_sequence_readback = _bounded_json_map_schema(depth=4)
_v4_sequence_readback["properties"] = {
    "steps": {
        "anyOf": [
            deepcopy(_v4_sequence_readback["additionalProperties"]),
            {"type": "array", "items": _bounded_json_map_schema(depth=4)},
        ]
    }
}
_collaborative_save["result_schema"]["properties"]["sequence"] = _v4_sequence_readback
_collaborative_save["request_schema"]["properties"]["brief_commit"] = deepcopy(_BRIEF_SCHEMAS["brief_commit_reference_v1"])
_collaborative_save["request_schema"]["properties"]["contract_version"] = {"type": "integer", "enum": [3, 4]}
# Outer operation metadata remains available to admission/capacity accounting.
# The supported oneOf branches enforce the actual external persistence boundary.
_v4_persist_properties = {
    name: deepcopy(_collaborative_save["request_schema"]["properties"][name])
    for name in (
        "operation",
        "contract_version",
        "brief_commit",
        "save_intent",
        "sequence_id",
        "budget_key",
        "capacity_requested",
        "engine_key",
    )
}
_v4_persist_properties["idempotency_key"] = {"type": "string", "minLength": 1, "maxLength": 128}
# The operator-owned prospect source (the answer to "where do the prospects come from"). The committed
# brief carries no such field, so the brief-first save takes it beside the commit reference, closed to the
# same three modes the older save validates.
_v4_persist_properties["prospect_source"] = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": ["generate", "selected_list", "manual"]},
        "list_id": {"anyOf": [{"type": "string", "maxLength": 128}, {"type": "null"}]},
        "list_name": {"anyOf": [{"type": "string", "maxLength": 300}, {"type": "null"}]},
    },
    "required": ["mode"],
    "additionalProperties": False,
}
_v4_persist_properties["operation"] = {"type": "string", "enum": ["persist_draft"]}
_v4_persist_properties["contract_version"] = {"type": "integer", "enum": [4]}
_v4_persist_properties["save_intent"] = {"type": "string", "enum": ["draft", "build"]}
_v4_other_operations = deepcopy(
    VERSIONED_ACTION_DECLARATIONS[(_draft_write_key, 3)]["request_schema"]
)
_v4_other_operations["properties"]["operation"]["enum"] = [
    operation
    for operation in _v4_other_operations["properties"]["operation"]["enum"]
    if operation != "persist_draft"
]
_collaborative_save["request_schema"]["properties"]["idempotency_key"] = deepcopy(
    _v4_persist_properties["idempotency_key"]
)
_collaborative_save["request_schema"]["oneOf"] = [
    {
        "type": "object",
        "properties": _v4_persist_properties,
        "required": ["operation", "contract_version", "brief_commit"],
        "additionalProperties": False,
    },
    _v4_other_operations,
]
ACTION_DECLARATIONS[_draft_write_key] = _collaborative_save


_brief_write_key = "sequence_builder.brief_collaboration.write"
VERSIONED_ACTION_DECLARATIONS[(_brief_write_key, 1)] = deepcopy(ACTION_DECLARATIONS[_brief_write_key])
_brief_publication_write = deepcopy(ACTION_DECLARATIONS[_brief_write_key])
_brief_publication_write["version"] = 2
_brief_publication_write["request_schema"] = _closed_union_object(
    _BRIEF_SCHEMAS["brief_publication_command_v1_request"]
)
ACTION_DECLARATIONS[_brief_write_key] = _brief_publication_write


# Static projection keeps the dependency-light Factory gate importable.
# Typed authority: research_database_read; exact parity is tested with the capability.
_DATABASE_READ_REQUEST_SCHEMA: dict[str, JsonValue] = {'additionalProperties': False,
 'properties': {'accounts_query': {'maxLength': 4096, 'minLength': 1, 'title': 'Accounts Query', 'type': 'string'},
                'effective_view_digest': {'pattern': '^[a-f0-9]{64}$', 'title': 'Effective View Digest', 'type': 'string'},
                'expected_snapshot_revision': {'maxLength': 64,
                                               'minLength': 1,
                                               'title': 'Expected Snapshot Revision',
                                               'type': 'string'},
                'kind': {'const': 'researchDatabaseView', 'title': 'Kind', 'type': 'string'},
                'version': {'const': 1, 'title': 'Version', 'type': 'integer'}},
 'required': ['kind', 'version', 'accounts_query', 'expected_snapshot_revision', 'effective_view_digest'],
 'title': 'DatabaseViewReference',
 'type': 'object'}

_DATABASE_READ_RESULT_SCHEMA: dict[str, JsonValue] = {'additionalProperties': False,
 'properties': {'actor_id': {'title': 'Actor Id', 'type': 'string'},
                'citation_id': {'pattern': '^research-db:[a-f0-9]{64}$', 'title': 'Citation Id', 'type': 'string'},
                'database_row_count': {'minimum': 0, 'title': 'Database Row Count', 'type': 'integer'},
                'disposition': {'const': 'ok', 'title': 'Disposition', 'type': 'string'},
                'execution_binding': {'additionalProperties': False,
                                      'properties': {'blueprint_id': {'maxLength': 64, 'title': 'Blueprint Id', 'type': 'string'},
                                                     'configuration_id': {'maxLength': 64,
                                                                          'minLength': 1,
                                                                          'title': 'Configuration Id',
                                                                          'type': 'string'},
                                                     'configuration_revision': {'pattern': '^[1-9][0-9]*$',
                                                                                'title': 'Configuration Revision',
                                                                                'type': 'string'},
                                                     'policy_digest': {'maxLength': 128,
                                                                       'minLength': 1,
                                                                       'title': 'Policy Digest',
                                                                       'type': 'string'}},
                                      'required': ['configuration_id', 'configuration_revision', 'blueprint_id', 'policy_digest'],
                                      'title': 'ExecutionBinding',
                                      'type': 'object'},
                'facet_scope': {'const': 'each_dimension_with_its_own_filter_relaxed',
                                'default': 'each_dimension_with_its_own_filter_relaxed',
                                'title': 'Facet Scope',
                                'type': 'string'},
                'facets': {'additionalProperties': False,
                           'properties': {'pms': {'additionalProperties': {'minimum': 0, 'type': 'integer'},
                                                  'title': 'Pms',
                                                  'type': 'object'},
                                          'researched': {'additionalProperties': {'minimum': 0, 'type': 'integer'},
                                                         'title': 'Researched',
                                                         'type': 'object'},
                                          'single_family': {'additionalProperties': {'minimum': 0, 'type': 'integer'},
                                                            'title': 'Single Family',
                                                            'type': 'object'},
                                          'size': {'additionalProperties': False,
                                                   'properties': {'presets': {'items': {'additionalProperties': False,
                                                                                        'properties': {'count': {'minimum': 0,
                                                                                                                 'title': 'Count',
                                                                                                                 'type': 'integer'},
                                                                                                       'max': {'anyOf': [{'type': 'integer'},
                                                                                                                         {'type': 'null'}],
                                                                                                               'title': 'Max'},
                                                                                                       'min': {'anyOf': [{'type': 'integer'},
                                                                                                                         {'type': 'null'}],
                                                                                                               'title': 'Min'}},
                                                                                        'required': ['min', 'max', 'count'],
                                                                                        'title': 'SizePreset',
                                                                                        'type': 'object'},
                                                                              'title': 'Presets',
                                                                              'type': 'array'},
                                                                  'total': {'minimum': 0, 'title': 'Total', 'type': 'integer'},
                                                                  'unknown': {'minimum': 0,
                                                                              'title': 'Unknown',
                                                                              'type': 'integer'}},
                                                   'required': ['unknown', 'total', 'presets'],
                                                   'title': 'SizeFacets',
                                                   'type': 'object'},
                                          'state': {'additionalProperties': {'minimum': 0, 'type': 'integer'},
                                                    'title': 'State',
                                                    'type': 'object'},
                                          'status': {'additionalProperties': {'minimum': 0, 'type': 'integer'},
                                                     'title': 'Status',
                                                     'type': 'object'},
                                          'tam': {'additionalProperties': {'minimum': 0, 'type': 'integer'},
                                                  'title': 'Tam',
                                                  'type': 'object'}},
                           'required': ['status', 'state', 'pms', 'single_family', 'tam', 'researched', 'size'],
                           'title': 'DatabaseFacets',
                           'type': 'object'},
                'funnel': {'items': {'additionalProperties': False,
                                     'properties': {'count': {'minimum': 0, 'title': 'Count', 'type': 'integer'},
                                                    'key': {'title': 'Key', 'type': 'string'},
                                                    'label': {'title': 'Label', 'type': 'string'},
                                                    'lost': {'anyOf': [{'type': 'integer'}, {'type': 'null'}], 'title': 'Lost'}},
                                     'required': ['key', 'label', 'count', 'lost'],
                                     'title': 'FunnelStep',
                                     'type': 'object'},
                           'title': 'Funnel',
                           'type': 'array'},
                'funnel_scope': {'const': 'status_filter_removed_unknown_territory_included',
                                 'default': 'status_filter_removed_unknown_territory_included',
                                 'title': 'Funnel Scope',
                                 'type': 'string'},
                'loaded_at': {'title': 'Loaded At', 'type': 'number'},
                'matching_row_count': {'minimum': 0, 'title': 'Matching Row Count', 'type': 'integer'},
                'organization_id': {'title': 'Organization Id', 'type': 'string'},
                'page': {'minimum': 1, 'title': 'Page', 'type': 'integer'},
                'page_count': {'minimum': 1, 'title': 'Page Count', 'type': 'integer'},
                'page_size': {'maximum': 50, 'minimum': 1, 'title': 'Page Size', 'type': 'integer'},
                'reference': {'additionalProperties': False,
                              'properties': {'accounts_query': {'maxLength': 4096,
                                                                'minLength': 1,
                                                                'title': 'Accounts Query',
                                                                'type': 'string'},
                                             'effective_view_digest': {'pattern': '^[a-f0-9]{64}$',
                                                                       'title': 'Effective View Digest',
                                                                       'type': 'string'},
                                             'expected_snapshot_revision': {'maxLength': 64,
                                                                            'minLength': 1,
                                                                            'title': 'Expected Snapshot Revision',
                                                                            'type': 'string'},
                                             'kind': {'const': 'researchDatabaseView', 'title': 'Kind', 'type': 'string'},
                                             'version': {'const': 1, 'title': 'Version', 'type': 'integer'}},
                              'required': ['kind',
                                           'version',
                                           'accounts_query',
                                           'expected_snapshot_revision',
                                           'effective_view_digest'],
                              'title': 'DatabaseViewReference',
                              'type': 'object'},
                'rows': {'items': {'additionalProperties': False,
                                   'properties': {'city': {'title': 'City', 'type': 'string'},
                                                  'contacts': {'minimum': 0, 'title': 'Contacts', 'type': 'integer'},
                                                  'customer': {'title': 'Customer', 'type': 'boolean'},
                                                  'domain': {'title': 'Domain', 'type': 'string'},
                                                  'duplicate': {'title': 'Duplicate', 'type': 'boolean'},
                                                  'icp_tier': {'title': 'Icp Tier', 'type': 'string'},
                                                  'id': {'title': 'Id', 'type': 'string'},
                                                  'in_tam': {'anyOf': [{'type': 'boolean'}, {'type': 'null'}], 'title': 'In Tam'},
                                                  'name': {'title': 'Name', 'type': 'string'},
                                                  'pms': {'title': 'Pms', 'type': 'string'},
                                                  'pms_group': {'title': 'Pms Group', 'type': 'string'},
                                                  'reason': {'title': 'Reason', 'type': 'string'},
                                                  'researched': {'title': 'Researched', 'type': 'boolean'},
                                                  'score': {'title': 'Score', 'type': 'integer'},
                                                  'single_family': {'anyOf': [{'type': 'boolean'}, {'type': 'null'}],
                                                                    'title': 'Single Family'},
                                                  'state': {'title': 'State', 'type': 'string'},
                                                  'state_group': {'title': 'State Group', 'type': 'string'},
                                                  'status': {'enum': ['ready', 'nearly', 'gap', 'excluded'],
                                                             'title': 'Status',
                                                             'type': 'string'},
                                                  'units': {'anyOf': [{'type': 'integer'}, {'type': 'null'}], 'title': 'Units'},
                                                  'units_confidence': {'anyOf': [{'type': 'number'}, {'type': 'null'}],
                                                                       'title': 'Units Confidence'},
                                                  'verified_decision_makers': {'minimum': 0,
                                                                               'title': 'Verified Decision Makers',
                                                                               'type': 'integer'}},
                                   'required': ['id',
                                                'name',
                                                'domain',
                                                'city',
                                                'state',
                                                'state_group',
                                                'pms',
                                                'pms_group',
                                                'units',
                                                'units_confidence',
                                                'single_family',
                                                'in_tam',
                                                'score',
                                                'icp_tier',
                                                'status',
                                                'reason',
                                                'contacts',
                                                'verified_decision_makers',
                                                'customer',
                                                'duplicate',
                                                'researched'],
                                   'title': 'DatabaseRow',
                                   'type': 'object'},
                         'maxItems': 50,
                         'title': 'Rows',
                         'type': 'array'},
                'schema_version': {'const': 'research_database_read.v1', 'title': 'Schema Version', 'type': 'string'},
                'source': {'title': 'Source', 'type': 'string'},
                'unique_account_count': {'minimum': 0, 'title': 'Unique Account Count', 'type': 'integer'}},
 'required': ['schema_version',
              'disposition',
              'organization_id',
              'actor_id',
              'reference',
              'execution_binding',
              'source',
              'loaded_at',
              'matching_row_count',
              'database_row_count',
              'unique_account_count',
              'page',
              'page_size',
              'page_count',
              'rows',
              'facets',
              'funnel',
              'citation_id'],
 'title': 'DatabaseReadResult',
 'type': 'object'}

_database_read_key = "research_tables.research_database.read"
ACTION_DECLARATIONS[_database_read_key] = {
    **_decl(_READ),
    "request_schema": _DATABASE_READ_REQUEST_SCHEMA,
    "result_schema": _DATABASE_READ_RESULT_SCHEMA,
    "error_schema": dict(ERROR_SCHEMA),
}

# Home's count projection. Window resolution and analytics remain service-owned.
_home_overview_io = ACTION_DECLARATIONS["analytics.home_overview.read"]
_home_overview_io["request_schema"] = {
    "type": "object",
    "properties": {
        "window": {"type": "string", "enum": ["7d", "30d", "90d"]},
        "start_date": {"type": "string", "format": "date"},
        "end_date": {"type": "string", "format": "date"},
    },
    "additionalProperties": False,
}
_home_count = {"type": "integer", "minimum": 0}
_home_reply_counts = {
    "type": "object", "properties": {"replies": _home_count},
    "required": ["replies"], "additionalProperties": False,
}
_home_window_fields = {
    "start_date": {"type": "string", "format": "date"},
    "end_date": {"type": "string", "format": "date"},
    "start": {"type": "string", "format": "date-time"},
    "end": {"type": "string", "format": "date-time"},
    "days": {"type": "integer", "minimum": 1, "maximum": 366},
    "timezone": {"type": "string"},
    "timezone_fallback": {"type": "boolean"},
    "is_default": {"type": "boolean"},
}
_home_overview_fields = {
    "sequence_scope": {"const": "organization", "type": "string"},
    "user_id": {"type": "null"},
    "overview": {
        "type": "object",
        "properties": {key: _home_count for key in (
            "total_sequences", "active_sequences", "total_enrollments", "active_enrollments"
        )},
        "required": ["total_sequences", "active_sequences", "total_enrollments", "active_enrollments"],
        "additionalProperties": False,
    },
    "last_30_days": _home_reply_counts,
    "previous_30_days": _home_reply_counts,
    "window": {
        "type": "object", "properties": _home_window_fields,
        "required": list(_home_window_fields), "additionalProperties": False,
    },
    "generated_at": {"type": "string", "format": "date-time"},
}
_home_overview_io["result_schema"] = {
    "type": "object", "properties": _home_overview_fields,
    "required": list(_home_overview_fields), "additionalProperties": False,
}
