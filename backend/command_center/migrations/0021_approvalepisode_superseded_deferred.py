"""Add the superseded episode status and the non-governed "Not now" deferral.

A newer proposal on the same supersede slot moves the older pending episode
``pending -> superseded`` (version + 1), so the database guard
``cc_guard_approval_episode_update`` widens BOTH its version clause and its
status clause to admit ``superseded``. Every other clause is byte-identical to
``0013_agentic_policy_authority``; the reverse restores the 0013 body exactly.

``deferred_at`` is a nullable column on an existing org-bearing table that
already carries its tenant-isolation policy, so no RLS declaration changes.
The trigger does not guard ``deferred_at``: the model ``save`` refuses a change
once the row left pending, and the queryset ``update`` refuses it outright.
"""

from django.db import migrations, models


APPROVAL_GUARD_WITH_SUPERSEDED_SQL = """
CREATE OR REPLACE FUNCTION cc_guard_approval_episode_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.organization_id IS DISTINCT FROM OLD.organization_id
       OR NEW.principal_kind IS DISTINCT FROM OLD.principal_kind
       OR NEW.principal_subject IS DISTINCT FROM OLD.principal_subject
       OR NEW.action_key IS DISTINCT FROM OLD.action_key
       OR NEW.action_version IS DISTINCT FROM OLD.action_version
       OR NEW.capability_request IS DISTINCT FROM OLD.capability_request
       OR NEW.request_hash IS DISTINCT FROM OLD.request_hash
       OR NEW.proposal_idempotency_key IS DISTINCT FROM OLD.proposal_idempotency_key
       OR NEW.safe_summary IS DISTINCT FROM OLD.safe_summary
       OR NEW.proposal_run_id IS DISTINCT FROM OLD.proposal_run_id
       OR NEW.mandate_version_id IS DISTINCT FROM OLD.mandate_version_id
       OR NEW.proposal_receipt_id IS DISTINCT FROM OLD.proposal_receipt_id
       OR NEW.expires_at IS DISTINCT FROM OLD.expires_at
    THEN
        RAISE EXCEPTION 'ApprovalEpisode proposal authority is immutable'
            USING ERRCODE = '23514';
    END IF;
    IF OLD.decision <> '' AND (
       NEW.decision IS DISTINCT FROM OLD.decision
       OR NEW.decision_idempotency_key IS DISTINCT FROM OLD.decision_idempotency_key
       OR NEW.decision_reason IS DISTINCT FROM OLD.decision_reason
       OR NEW.decided_by_id IS DISTINCT FROM OLD.decided_by_id
       OR NEW.decided_at IS DISTINCT FROM OLD.decided_at
    ) THEN
        RAISE EXCEPTION 'ApprovalEpisode decision is immutable'
            USING ERRCODE = '23514';
    END IF;
    IF NEW.version IS DISTINCT FROM OLD.version AND NOT (
       NEW.version = OLD.version + 1
       AND OLD.status = 'pending'
       AND NEW.status IN ('approved', 'rejected', 'expired', 'superseded')
    ) THEN
        RAISE EXCEPTION 'ApprovalEpisode version transition is invalid'
            USING ERRCODE = '23514';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
       (OLD.status = 'pending' AND NEW.status IN ('approved', 'rejected', 'expired', 'superseded'))
       OR (OLD.status = 'approved' AND NEW.status = 'executing')
       OR (OLD.status = 'executing' AND NEW.status IN ('completed', 'failed', 'denied'))
    ) THEN
        RAISE EXCEPTION 'ApprovalEpisode status transition is invalid'
            USING ERRCODE = '23514';
    END IF;
    IF OLD.resolution_run_id IS NOT NULL
       AND NEW.resolution_run_id IS DISTINCT FROM OLD.resolution_run_id
    THEN
        RAISE EXCEPTION 'ApprovalEpisode resolution run is immutable'
            USING ERRCODE = '23514';
    END IF;
    IF OLD.effect_receipt_id IS NOT NULL
       AND NEW.effect_receipt_id IS DISTINCT FROM OLD.effect_receipt_id
    THEN
        RAISE EXCEPTION 'ApprovalEpisode effect receipt is immutable'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS cc_approval_episode_guard
    ON command_center_approvalepisode;
CREATE TRIGGER cc_approval_episode_guard
    BEFORE UPDATE ON command_center_approvalepisode
    FOR EACH ROW EXECUTE FUNCTION cc_guard_approval_episode_update();
"""

#: The 0013 body, restored verbatim on reverse.
APPROVAL_GUARD_0013_SQL = """
CREATE OR REPLACE FUNCTION cc_guard_approval_episode_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.organization_id IS DISTINCT FROM OLD.organization_id
       OR NEW.principal_kind IS DISTINCT FROM OLD.principal_kind
       OR NEW.principal_subject IS DISTINCT FROM OLD.principal_subject
       OR NEW.action_key IS DISTINCT FROM OLD.action_key
       OR NEW.action_version IS DISTINCT FROM OLD.action_version
       OR NEW.capability_request IS DISTINCT FROM OLD.capability_request
       OR NEW.request_hash IS DISTINCT FROM OLD.request_hash
       OR NEW.proposal_idempotency_key IS DISTINCT FROM OLD.proposal_idempotency_key
       OR NEW.safe_summary IS DISTINCT FROM OLD.safe_summary
       OR NEW.proposal_run_id IS DISTINCT FROM OLD.proposal_run_id
       OR NEW.mandate_version_id IS DISTINCT FROM OLD.mandate_version_id
       OR NEW.proposal_receipt_id IS DISTINCT FROM OLD.proposal_receipt_id
       OR NEW.expires_at IS DISTINCT FROM OLD.expires_at
    THEN
        RAISE EXCEPTION 'ApprovalEpisode proposal authority is immutable'
            USING ERRCODE = '23514';
    END IF;
    IF OLD.decision <> '' AND (
       NEW.decision IS DISTINCT FROM OLD.decision
       OR NEW.decision_idempotency_key IS DISTINCT FROM OLD.decision_idempotency_key
       OR NEW.decision_reason IS DISTINCT FROM OLD.decision_reason
       OR NEW.decided_by_id IS DISTINCT FROM OLD.decided_by_id
       OR NEW.decided_at IS DISTINCT FROM OLD.decided_at
    ) THEN
        RAISE EXCEPTION 'ApprovalEpisode decision is immutable'
            USING ERRCODE = '23514';
    END IF;
    IF NEW.version IS DISTINCT FROM OLD.version AND NOT (
       NEW.version = OLD.version + 1
       AND OLD.status = 'pending'
       AND NEW.status IN ('approved', 'rejected', 'expired')
    ) THEN
        RAISE EXCEPTION 'ApprovalEpisode version transition is invalid'
            USING ERRCODE = '23514';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
       (OLD.status = 'pending' AND NEW.status IN ('approved', 'rejected', 'expired'))
       OR (OLD.status = 'approved' AND NEW.status = 'executing')
       OR (OLD.status = 'executing' AND NEW.status IN ('completed', 'failed', 'denied'))
    ) THEN
        RAISE EXCEPTION 'ApprovalEpisode status transition is invalid'
            USING ERRCODE = '23514';
    END IF;
    IF OLD.resolution_run_id IS NOT NULL
       AND NEW.resolution_run_id IS DISTINCT FROM OLD.resolution_run_id
    THEN
        RAISE EXCEPTION 'ApprovalEpisode resolution run is immutable'
            USING ERRCODE = '23514';
    END IF;
    IF OLD.effect_receipt_id IS NOT NULL
       AND NEW.effect_receipt_id IS DISTINCT FROM OLD.effect_receipt_id
    THEN
        RAISE EXCEPTION 'ApprovalEpisode effect receipt is immutable'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS cc_approval_episode_guard
    ON command_center_approvalepisode;
CREATE TRIGGER cc_approval_episode_guard
    BEFORE UPDATE ON command_center_approvalepisode
    FOR EACH ROW EXECUTE FUNCTION cc_guard_approval_episode_update();
"""


def _install_superseded_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(APPROVAL_GUARD_WITH_SUPERSEDED_SQL)


def _restore_0013_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(APPROVAL_GUARD_0013_SQL)


class Migration(migrations.Migration):

    dependencies = [
        ("command_center", "0020_approvalpreference"),
    ]

    operations = [
        migrations.AddField(
            model_name="approvalepisode",
            name="deferred_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="approvalepisode",
            name="status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("approved", "Approved"),
                    ("rejected", "Rejected"),
                    ("executing", "Executing"),
                    ("completed", "Completed"),
                    ("denied", "Denied"),
                    ("failed", "Failed"),
                    ("expired", "Expired"),
                    ("superseded", "Superseded"),
                ],
                db_index=True,
                default="pending",
                max_length=20,
            ),
        ),
        migrations.RunPython(_install_superseded_guard, _restore_0013_guard),
    ]
