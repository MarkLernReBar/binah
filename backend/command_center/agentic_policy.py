"""D20 episodic approval and bounded pilot-mandate authority."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Mapping, Sequence

from django.db import connections, transaction
from django.db.models import F, Sum
from django.utils import timezone

from task_outbox.contracts import CallContext, UserPrincipal, canonical_request_hash
from tenancy.connection_manager import current_tenant_db_alias

from .approval_summary import approval_supersede_slot, build_typed_approval_summary
from .capability_specs import CapabilityActionSpec, get_capability_action_spec
from .models import (
    ApprovalEpisode,
    ApprovalPreference,
    CapabilityInvocationReceipt,
    EngineRun,
    PilotMandate,
    PilotMandateBudgetReservation,
    PilotMandateVersion,
    PolicyDecision,
)
from .runtime_event_store import bind_organization_in_current_transaction

logger = logging.getLogger(__name__)

#: The card line when the plan numbers cannot be read. The operator is told the card is silent on
#: the count and why, so the missing line is never mistaken for "no limit".
OVERSAMPLING_CARD_UNAVAILABLE = (
    "I could not work out how many companies Research will try, so this card does not say."
)


class AgenticPolicyDenied(PermissionError):
    def __init__(self, message: str, *, reason_code: str) -> None:
        super().__init__(message)
        self.denial_stage = "agentic_policy"
        self.reason_code = reason_code


@dataclass(frozen=True, slots=True)
class AuthorityDecision:
    pending_result: Mapping[str, Any] | None = None
    mandate_version: PilotMandateVersion | None = None
    approval_episode: ApprovalEpisode | None = None
    reservation: PilotMandateBudgetReservation | None = None


PILOT_STOP_CONDITIONS = frozenset(
    {
        "on_any_failure",
        "on_policy_denial",
        "on_budget_exhaustion",
        "on_approval_rejection",
        "on_objective_complete",
    }
)

#: The closed operator vocabulary a success criterion may use. Anything else is
#: a configuration error, not a looser match: an open vocabulary would let a
#: fuzzy operator turn an unmet goal into a completed mandate.
PILOT_SUCCESS_OPERATORS = frozenset({"eq", "gt", "gte", "lt", "lte"})

#: The closed vocabulary a rejection's machine-readable reason code may use. The
#: operator's own words stay in ``decision_reason``; this code is the stable
#: taxonomy an eval digest groups rejections by. Anything outside this set is a
#: configuration error, never an approximate match, and only a rejection may
#: carry one -- an approval has no rejection to classify.
PILOT_REJECTION_REASON_CODES: frozenset[str] = frozenset(
    {
        "wrong_audience",
        "wrong_timing",
        "tone_or_voice_mismatch",
        "factual_or_grounding_error",
        "policy_or_compliance_risk",
        "budget_or_volume_limit",
        "other",
    }
)


def _finite_number(value: Any) -> int | float | None:
    """Return the finite number in ``value``; ``None`` for bools, strings and non-finites.

    An integer is returned unchanged. Round-tripping it through ``float`` would
    make ``2**53`` and ``2**53 + 1`` compare equal and would overflow on a very
    large measured count, so an ``int`` keeps its exact comparison.
    """

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return None


def evaluate_pilot_success_criteria(
    criteria: Sequence[Mapping[str, Any]],
    observations: Mapping[str, Any],
) -> bool:
    """Decide a pilot mandate's goal from measured observations, deterministically.

    Every criterion is ``{metric, op, threshold}`` against the closed operator
    set. An empty criteria list is never success, a criterion without a metric
    name or threshold is a configuration error, an unknown operator is a
    configuration error, and an unobserved metric is simply unmet. Every
    criterion is validated before any predicate is evaluated, so a malformed
    criterion raises no matter what the observations say. Thresholds must be
    finite numbers -- an infinite threshold would make a criterion trivially
    true -- and an observation that is missing, non-numeric or non-finite is
    unmet rather than coerced into a number that satisfies the goal. This is
    the only path that may close a mandate through ``on_objective_complete``:
    the model reports observations, it never declares its own goal complete.
    """

    if isinstance(criteria, (str, bytes)) or not isinstance(criteria, Sequence):
        raise ValueError("success criteria must be a list of criteria")
    if not isinstance(observations, Mapping):
        raise ValueError("observations must be an object of measured numbers")
    criteria_list = list(criteria or [])
    if not criteria_list:
        return False
    validated: list[tuple[str, str, int | float]] = []
    for criterion in criteria_list:
        if not isinstance(criterion, Mapping):
            raise ValueError("success criterion must be an object")
        metric = str(criterion.get("metric") or "").strip()
        if not metric:
            raise ValueError("success criterion requires a metric name")
        operator_name = str(criterion.get("op") or "").strip()
        if operator_name not in PILOT_SUCCESS_OPERATORS:
            raise ValueError(
                "unsupported success criterion operator: " + operator_name
            )
        threshold = _finite_number(criterion.get("threshold"))
        if threshold is None:
            raise ValueError("success criterion requires a numeric threshold")
        validated.append((metric, operator_name, threshold))
    for metric, operator_name, threshold in validated:
        observed = _finite_number(observations.get(metric))
        if observed is None:
            return False
        if operator_name == "eq":
            met = observed == threshold
        elif operator_name == "gt":
            met = observed > threshold
        elif operator_name == "gte":
            met = observed >= threshold
        elif operator_name == "lt":
            met = observed < threshold
        else:
            met = observed <= threshold
        if not met:
            return False
    return True


def _normalized_stop_conditions(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("stop_conditions must be a list")
    normalized = sorted({str(item).strip() for item in value if str(item).strip()})
    unknown = set(normalized).difference(PILOT_STOP_CONDITIONS)
    if unknown:
        raise ValueError(
            "unsupported stop_conditions: " + ", ".join(sorted(unknown))
        )
    return normalized


def _apply_pilot_stop_condition(
    version: PilotMandateVersion | None,
    *,
    condition: str,
    terminal_reason: str,
    terminal_status: str = PilotMandate.Status.STOPPED,
) -> bool:
    if version is None or condition not in set(version.stop_conditions or []):
        return False
    mandate = PilotMandate.objects.select_for_update().get(id=version.mandate_id)
    if mandate.status != PilotMandate.Status.ACTIVE:
        return False
    mandate.status = terminal_status
    mandate.terminal_reason = terminal_reason[:120]
    if terminal_status == PilotMandate.Status.STOPPED:
        mandate.stopped_at = timezone.now()
        update_fields = ["status", "terminal_reason", "stopped_at", "updated_at"]
    else:
        update_fields = ["status", "terminal_reason", "updated_at"]
    mandate.save(update_fields=update_fields)
    PilotMandateBudgetReservation.objects.filter(
        mandate_version__mandate=mandate,
        status=PilotMandateBudgetReservation.Status.RESERVED,
    ).update(status=PilotMandateBudgetReservation.Status.RELEASED)
    return True


def complete_pilot_mandate_if_objective_met(
    version: PilotMandateVersion | None,
    *,
    criteria: Sequence[Mapping[str, Any]],
    observations: Mapping[str, float | int],
) -> bool:
    """Close an armed mandate as COMPLETED when its measured goal is met.

    Fires only when the mandate version explicitly armed the
    ``on_objective_complete`` stop condition and every success criterion is
    satisfied by the supplied observations. An unarmed mandate stays active no
    matter how good the observations look, and unmet or malformed criteria
    never stop or complete anything (malformed criteria raise through the
    evaluator).

    Like every other ``_apply_pilot_stop_condition`` call site, the caller
    must already hold the tenant atomic —
    ``transaction.atomic(using=current_tenant_db_alias())`` with the
    organization bound — because the stop locks the mandate row and writes the
    reservation ledger.
    """

    if version is None or "on_objective_complete" not in set(
        version.stop_conditions or []
    ):
        return False
    if not evaluate_pilot_success_criteria(criteria, observations):
        return False
    return _apply_pilot_stop_condition(
        version,
        condition="on_objective_complete",
        terminal_reason="stop_condition_on_objective_complete",
        terminal_status=PilotMandate.Status.COMPLETED,
    )


@dataclass(frozen=True, slots=True)
class PilotObjectiveEvaluation:
    """One operator-declared objective evaluation, with the durable version state."""

    version: PilotMandateVersion
    met: bool


def _mandate_version_number(value: Any) -> int:
    """The positive integer version the request names; anything else is an input error."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("mandate_version must be a positive integer")
    return value


def evaluate_pilot_mandate_objective(
    *,
    context: CallContext,
    mandate_id: str,
    mandate_version: Any,
    criteria: Any,
    observations: Any,
) -> PilotObjectiveEvaluation:
    """Evaluate an operator's declared goal against that operator's measurements.

    The mandate's own ``objective`` is prose, not a machine-checkable goal, so
    the criteria and the observations are supplied by the authenticated
    operator at evaluation time and nothing is inferred from the mandate text.
    No agent reaches this path: a caller may only report what it measured, and
    only a goal every criterion satisfies may close a mandate that armed
    ``on_objective_complete``.

    The mandate must be bound to the calling principal, to that principal's
    live Membership, to the current version, and be ACTIVE. The mandate row is
    locked before any criterion is evaluated, so a version bump cannot
    interleave with an evaluation of the version it replaced. The returned
    state is read back from the database, never echoed from the in-memory
    instance.

    Opens its own atomic (the door may already hold one) and binds the
    organization before the locked read, exactly like the sibling mandate
    entry points, because the stop-condition write below touches the mandate
    and reservation ledgers.
    """

    organization, actor = _actor_for_context(context)
    membership = _current_linked_membership(organization=organization, actor=actor)
    normalized_mandate_id = str(mandate_id or "").strip()
    if not normalized_mandate_id:
        raise ValueError("mandate_id is required")
    expected_version = _mandate_version_number(mandate_version)
    # Validate the whole declaration before the locked read, so a malformed
    # criterion is an input error rather than an unexplained unmet goal.
    met = evaluate_pilot_success_criteria(criteria, observations)
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        bind_organization_in_current_transaction(organization, using=using)
        mandate = (
            PilotMandate.objects.using(using)
            .select_for_update()
            .filter(organization=organization, id=normalized_mandate_id)
            .first()
        )
        if mandate is None:
            raise AgenticPolicyDenied("mandate not found", reason_code="mandate_not_found")
        if mandate.principal_subject != context.principal.subject:
            raise AgenticPolicyDenied(
                "mandate principal mismatch", reason_code="principal_mismatch"
            )
        if mandate.membership_id != membership.membership_id:
            raise AgenticPolicyDenied(
                "mandate Membership binding changed",
                reason_code="mandate_membership_mismatch",
            )
        if mandate.current_version != expected_version:
            raise AgenticPolicyDenied(
                "mandate version is stale", reason_code="mandate_version_stale"
            )
        if mandate.status != PilotMandate.Status.ACTIVE:
            raise AgenticPolicyDenied(
                "mandate is not active", reason_code="mandate_not_active"
            )
        version = (
            PilotMandateVersion.objects.using(using)
            .filter(
                organization=organization,
                mandate_id=mandate.id,
                version=expected_version,
            )
            .first()
        )
        if version is None:
            raise AgenticPolicyDenied(
                "mandate version is stale", reason_code="mandate_version_stale"
            )
        if version.expires_at <= timezone.now():
            # Mirrors ``_load_mandate_authority``: an expired version may not
            # authorize new work, so it may not complete a mandate either. The
            # refusal is write-free here, exactly as it is in the loader.
            raise AgenticPolicyDenied("mandate expired", reason_code="mandate_expired")
        if met:
            # ``complete_pilot_mandate_if_objective_met`` re-evaluates the same
            # pure criteria; an unarmed mandate stays active no matter what the
            # operator measured, and an unmet goal is never sent down that path.
            complete_pilot_mandate_if_objective_met(
                version, criteria=criteria, observations=observations
            )
        stored = (
            PilotMandateVersion.objects.using(using)
            .select_related("mandate")
            .get(pk=version.pk)
        )
        return PilotObjectiveEvaluation(version=stored, met=met)


def _apply_authority_denial_stop(
    *,
    context: CallContext,
    authority_ref: Any,
    reason_code: str,
) -> None:
    with transaction.atomic(using=current_tenant_db_alias()):
        # First statement of this owned atomic: the stop-condition writes below
        # touch the mandate and reservation ledgers, and this worker callback can
        # run with no other live bind on the connection (the door's and the task
        # substrate's binds are the only covers, and neither is guaranteed here).
        bind_organization_in_current_transaction(
            context.org_id, using=current_tenant_db_alias()
        )
        version = PilotMandateVersion.objects.filter(
            organization_id=context.org_id,
            mandate_id=authority_ref.authority_id,
            version=authority_ref.authority_version,
        ).first()
        if reason_code == "mandate_budget_exhausted":
            _apply_pilot_stop_condition(
                version,
                condition="on_budget_exhaustion",
                terminal_reason="stop_condition_on_budget_exhaustion",
                terminal_status=PilotMandate.Status.BUDGET_EXHAUSTED,
            )
        else:
            _apply_pilot_stop_condition(
                version,
                condition="on_policy_denial",
                terminal_reason=f"stop_condition_{reason_code}",
            )


def _current_linked_membership(*, organization: Any, actor: Any) -> Any:
    from users.command_center_service import resolve_linked_membership_authority

    membership = resolve_linked_membership_authority(
        organization=organization,
        actor=actor,
    )
    if membership is None:
        raise AgenticPolicyDenied(
            "active linked Membership required",
            reason_code="membership_not_linked",
        )
    return membership


def _actor_for_context(context: CallContext) -> tuple[Any, Any]:
    from users.command_center_service import (
        find_command_center_organization_by_id,
        find_command_center_user_by_id,
    )

    if not isinstance(context, CallContext) or not isinstance(context.principal, UserPrincipal):
        raise AgenticPolicyDenied(
            "human authority requires a trusted user CallContext",
            reason_code="user_principal_required",
        )
    organization = find_command_center_organization_by_id(str(context.org_id))
    actor = find_command_center_user_by_id(context.principal.subject)
    if organization is None or actor is None:
        raise AgenticPolicyDenied(
            "trusted principal could not be resolved",
            reason_code="principal_unknown",
        )
    _current_linked_membership(organization=organization, actor=actor)
    return organization, actor


def _risk_for_spec(spec: CapabilityActionSpec) -> int:
    if spec.effect == "read":
        return 0
    if spec.effect in {"provider_write", "async_effect"}:
        return 3
    # A local apply is an account-data change like a local write, so the card
    # says so. Every other action keeps its existing label classification.
    return 2 if spec.action in {"write", "apply"} else 1


_BRAIN_NOTE_WRITE = "organization_knowledge.brain_note.write"
_APPROVAL_CHANGE_LIMIT = 12
#: First change line of an episode that superseded an older pending one.
REPLACES_EARLIER_REQUEST_LINE = "Replaces your earlier request."
_APPROVAL_TEXT_LIMIT = 500


def _approval_text(value: Any, *, limit: int = _APPROVAL_TEXT_LIMIT) -> str:
    """Return bounded single-line copy suitable for an immutable approval."""

    if not isinstance(value, str):
        return ""
    normalized = " ".join(value.split()).strip()
    if len(normalized) <= limit:
        return normalized
    return normalized[: max(0, limit - 1)].rstrip() + "…"


def _approval_risk_label(spec: CapabilityActionSpec) -> str:
    return {
        0: "Read only",
        1: "Limited account change",
        2: "Account data change",
        3: "External or queued effect",
    }[_risk_for_spec(spec)]


def _approval_consequence(spec: CapabilityActionSpec) -> str:
    if spec.effect == "read":
        return "This reads authorized data and does not change it."
    if spec.effect == "local_write":
        return "The approved change will be saved to your account."
    if spec.effect == "provider_write":
        return "The approved change may update an external provider."
    return "The approved work will be queued and may continue after this conversation."


#: The approve button's name on the card for a finished Research brief.
RESEARCH_START_ACTION_LABEL = "Start research"

def _brain_note_approval_copy(request: Mapping[str, Any]) -> dict[str, Any] | None:
    """Plain copy for a shared Brain note: the words, the place, who sees it, the stamp.

    Returns None when the request carries no title and text, so the generic copy
    still applies to a malformed request.
    """

    title = _approval_text(request.get("title"), limit=120)
    text = _approval_text(request.get("text"), limit=400)
    if not title or not text:
        return None
    category = _approval_text(request.get("category"), limit=60)
    source_note = _approval_text(request.get("source_note"), limit=160)
    return {
        "outcome": f"Add “{title}” to the shared Brain for review.",
        "scope": "The shared Company Brain review queue. Nothing is published yet.",
        "risk": "Account data change",
        "consequence": (
            "Your administrators review it. Only after they accept it does the team see it as "
            "company knowledge. Reject it and nothing is written."
        ),
        "changes": [
            f"Note text: “{text}”",
            *([f"Category: {category}."] if category else []),
            (
                f"Filed as a proposal under your name, with the source you gave ({source_note}) "
                "and today’s date."
                if source_note
                else "Filed as a proposal under your name, with this conversation as the source and today’s date."
            ),
        ],
    }


def _safe_approval_summary(
    spec: CapabilityActionSpec,
    request: Mapping[str, Any],
    request_hash: str,
    *,
    organization: Any = None,
    actor: Any = None,
    replaces_approval_id: str = "",
) -> dict[str, Any]:
    """Immutable review copy for one pending approval.

    ``replaces_approval_id`` names the pending episode this proposal superseded:
    the copy then leads its changes with ``REPLACES_EARLIER_REQUEST_LINE`` and
    carries the id, so the card says it replaces the earlier request.

    Shared Brain notes carry their own summary. Other registered actions use
    their typed approval builder when one is available.
    """

    if spec.key == _BRAIN_NOTE_WRITE and (brain_copy := _brain_note_approval_copy(request)):
        summary = brain_copy
    else:
        typed_summary = build_typed_approval_summary(
            action_key=spec.key, request=request, organization=organization, actor=actor,
        )
        summary = (
            {
                "risk": _approval_risk_label(spec),
                "consequence": _approval_consequence(spec),
                **dict(typed_summary),
            }
            if typed_summary is not None
            else None
        )
    if summary is None:
        summary = {
            "outcome": _approval_text(spec.description),
            "scope": "Only the authorized records covered by this request.",
            "risk": _approval_risk_label(spec),
            "consequence": _approval_consequence(spec),
            "changes": ["Apply the validated request within the authorized scope."],
        }
    changes: list[str] = [REPLACES_EARLIER_REQUEST_LINE] if replaces_approval_id else []
    for item in summary.get("changes") or ():
        change = _approval_text(item)
        if change and change not in changes:
            changes.append(change)
        if len(changes) >= _APPROVAL_CHANGE_LIMIT:
            break
    payload = {
        "outcome": _approval_text(summary.get("outcome")),
        "scope": _approval_text(summary.get("scope")),
        "risk": _approval_text(summary.get("risk"), limit=200),
        "consequence": _approval_text(summary.get("consequence")),
        "changes": changes,
        "request_hash": request_hash,
        # Present only when the card has a plainer name for its approve button.
        **(
            {"action_label": _approval_text(summary.get("action_label"), limit=40)}
            if summary.get("action_label")
            else {}
        ),
    }
    if replaces_approval_id:
        payload["replaces_approval_id"] = str(replaces_approval_id)
    return payload


def _normalized_actions(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise ValueError("allowed_actions must be a non-empty list")
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for row in value:
        if not isinstance(row, Mapping):
            raise ValueError("each allowed action must be an object")
        key = str(row.get("key") or "").strip()
        version = row.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError("each allowed action requires a positive version")
        spec = get_capability_action_spec(key, version)
        identity = (spec.key, spec.version)
        if identity not in seen:
            normalized.append({"key": spec.key, "version": spec.version})
            seen.add(identity)
    return sorted(normalized, key=lambda row: (row["key"], row["version"]))


def _version_payload(
    *,
    objective: str,
    allowed_actions: list[dict[str, Any]],
    risk_ceiling: int,
    time_budget_seconds: int,
    cost_budget_microunits: int,
    effect_budget: int,
    expires_at: Any,
    approval_checkpoints: list[str],
    stop_conditions: list[str],
) -> dict[str, Any]:
    return {
        "objective": objective,
        "allowed_actions": allowed_actions,
        "risk_ceiling": risk_ceiling,
        "time_budget_seconds": time_budget_seconds,
        "cost_budget_microunits": cost_budget_microunits,
        "effect_budget": effect_budget,
        "expires_at": expires_at.isoformat(),
        "approval_checkpoints": sorted(set(approval_checkpoints)),
        "stop_conditions": sorted(set(stop_conditions)),
    }


def create_pilot_mandate(
    *,
    context: CallContext,
    request: Mapping[str, Any],
) -> PilotMandateVersion:
    organization, actor = _actor_for_context(context)
    membership = _current_linked_membership(organization=organization, actor=actor)
    objective = str(request.get("objective") or "").strip()
    if not objective:
        raise ValueError("objective is required")
    allowed_actions = _normalized_actions(request.get("allowed_actions"))
    risk_ceiling = int(request.get("risk_ceiling", 0))
    if not 0 <= risk_ceiling <= 3:
        raise ValueError("risk_ceiling must be between 0 and 3")
    expires_at = request.get("expires_at")
    if not hasattr(expires_at, "tzinfo"):
        from django.utils.dateparse import parse_datetime

        expires_at = parse_datetime(str(expires_at or ""))
    if expires_at is None or expires_at <= timezone.now():
        raise ValueError("expires_at must be a future timestamp")
    time_budget = max(0, int(request.get("time_budget_seconds", 0)))
    cost_budget = max(0, int(request.get("cost_budget_microunits", 0)))
    effect_budget = max(0, int(request.get("effect_budget", 0)))
    checkpoints = [str(item) for item in request.get("approval_checkpoints") or []]
    stops = _normalized_stop_conditions(request.get("stop_conditions") or [])
    payload = _version_payload(
        objective=objective,
        allowed_actions=allowed_actions,
        risk_ceiling=risk_ceiling,
        time_budget_seconds=time_budget,
        cost_budget_microunits=cost_budget,
        effect_budget=effect_budget,
        expires_at=expires_at,
        approval_checkpoints=checkpoints,
        stop_conditions=stops,
    )
    with transaction.atomic(using=current_tenant_db_alias()):
        # First statement of this owned atomic: bind app.org_id before the
        # mandate and version creates. Without it the writes run under an empty
        # GUC, which the fail-closed WITH CHECK refuses the moment the
        # application role stops carrying BYPASSRLS.
        bind_organization_in_current_transaction(
            organization, using=current_tenant_db_alias()
        )
        mandate = PilotMandate.objects.create(
            organization=organization,
            principal_kind="user",
            principal_subject=context.principal.subject,
            membership_id=membership.membership_id,
            created_by=actor,
        )
        version = PilotMandateVersion.objects.create(
            organization=organization,
            mandate=mandate,
            membership_id=membership.membership_id,
            version=1,
            authority_hash=canonical_request_hash(
                {
                    "organization_id": str(organization.id),
                    "mandate_id": str(mandate.id),
                    "version": 1,
                    **payload,
                }
            ),
            **payload,
        )
        version.refresh_from_db()
    return version


def version_pilot_mandate(
    *,
    context: CallContext,
    mandate_id: str,
    request: Mapping[str, Any],
) -> PilotMandateVersion:
    organization, actor = _actor_for_context(context)
    membership = _current_linked_membership(organization=organization, actor=actor)
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: the mandate row lock and the
        # next version's create below are org-scoped ledger writes, and this
        # entry is reachable from request and worker paths alike.
        bind_organization_in_current_transaction(organization, using=using)
        mandate = (
            PilotMandate.objects.using(using)
            .select_for_update()
            .filter(organization=organization, id=mandate_id)
            .first()
        )
        if mandate is None:
            raise AgenticPolicyDenied("mandate not found", reason_code="mandate_not_found")
        if mandate.principal_subject != context.principal.subject:
            raise AgenticPolicyDenied("mandate principal mismatch", reason_code="principal_mismatch")
        if mandate.membership_id != membership.membership_id:
            raise AgenticPolicyDenied(
                "mandate Membership binding changed",
                reason_code="mandate_membership_mismatch",
            )
        previous = mandate.versions.get(version=mandate.current_version)
        merged = {
            "objective": request.get("objective", previous.objective),
            "allowed_actions": request.get("allowed_actions", previous.allowed_actions),
            "risk_ceiling": request.get("risk_ceiling", previous.risk_ceiling),
            "time_budget_seconds": request.get(
                "time_budget_seconds", previous.time_budget_seconds
            ),
            "cost_budget_microunits": request.get(
                "cost_budget_microunits", previous.cost_budget_microunits
            ),
            "effect_budget": request.get("effect_budget", previous.effect_budget),
            "expires_at": request.get("expires_at", previous.expires_at),
            "approval_checkpoints": request.get(
                "approval_checkpoints", previous.approval_checkpoints
            ),
            "stop_conditions": request.get("stop_conditions", previous.stop_conditions),
        }
        next_version = create_pilot_mandate_version(
            organization=organization,
            mandate=mandate,
            previous=previous,
            membership_id=membership.membership_id,
            request=merged,
        )
        mandate.current_version = next_version.version
        mandate.save(update_fields=["current_version", "updated_at"])
        return next_version


def create_pilot_mandate_version(
    *,
    organization: Any,
    mandate: PilotMandate,
    previous: PilotMandateVersion,
    membership_id: Any,
    request: Mapping[str, Any],
) -> PilotMandateVersion:
    allowed_actions = _normalized_actions(request.get("allowed_actions"))
    expires_at = request.get("expires_at")
    if not hasattr(expires_at, "tzinfo"):
        from django.utils.dateparse import parse_datetime

        expires_at = parse_datetime(str(expires_at or ""))
    if expires_at is None or expires_at <= timezone.now():
        raise ValueError("expires_at must be a future timestamp")
    risk_ceiling = int(request.get("risk_ceiling", 0))
    if not 0 <= risk_ceiling <= 3:
        raise ValueError("risk_ceiling must be between 0 and 3")
    payload = _version_payload(
        objective=str(request.get("objective") or "").strip(),
        allowed_actions=allowed_actions,
        risk_ceiling=risk_ceiling,
        time_budget_seconds=max(0, int(request.get("time_budget_seconds", 0))),
        cost_budget_microunits=max(0, int(request.get("cost_budget_microunits", 0))),
        effect_budget=max(0, int(request.get("effect_budget", 0))),
        expires_at=expires_at,
        approval_checkpoints=[
            str(item) for item in request.get("approval_checkpoints") or []
        ],
        stop_conditions=_normalized_stop_conditions(
            request.get("stop_conditions") or []
        ),
    )
    version_number = previous.version + 1
    version = PilotMandateVersion.objects.create(
        organization=organization,
        mandate=mandate,
        membership_id=membership_id,
        version=version_number,
        supersedes=previous,
        authority_hash=canonical_request_hash(
            {
                "organization_id": str(organization.id),
                "mandate_id": str(mandate.id),
                "version": version_number,
                **payload,
            }
        ),
        **payload,
    )
    version.refresh_from_db()
    return version


def terminate_pilot_mandate(
    *,
    context: CallContext,
    mandate_id: str,
    operation: str,
    reason: str = "",
    expected_version: int | None = None,
) -> PilotMandate:
    organization, actor = _actor_for_context(context)
    membership = _current_linked_membership(organization=organization, actor=actor)
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: the terminal mandate save and
        # the bulk reservation release below are org-scoped ledger writes that
        # must not run under an empty app.org_id on flip day.
        bind_organization_in_current_transaction(organization, using=using)
        mandate = (
            PilotMandate.objects.using(using)
            .select_for_update()
            .filter(organization=organization, id=mandate_id)
            .first()
        )
        if mandate is None:
            raise AgenticPolicyDenied("mandate not found", reason_code="mandate_not_found")
        if mandate.principal_subject != context.principal.subject:
            raise AgenticPolicyDenied("mandate principal mismatch", reason_code="principal_mismatch")
        if mandate.membership_id != membership.membership_id:
            raise AgenticPolicyDenied(
                "mandate Membership binding changed",
                reason_code="mandate_membership_mismatch",
            )
        if expected_version is not None and mandate.current_version != expected_version:
            raise AgenticPolicyDenied(
                "mandate version is stale",
                reason_code="mandate_version_stale",
            )
        now = timezone.now()
        if operation == "stop":
            mandate.status = PilotMandate.Status.STOPPED
            mandate.stopped_at = now
        elif operation == "revoke":
            mandate.status = PilotMandate.Status.REVOKED
            mandate.revoked_at = now
        else:
            raise ValueError("operation must be stop or revoke")
        mandate.terminal_reason = str(reason or operation)[:120]
        mandate.save(
            update_fields=[
                "status",
                "stopped_at",
                "revoked_at",
                "terminal_reason",
                "updated_at",
            ]
        )
        PilotMandateBudgetReservation.objects.using(using).filter(
            mandate_version__mandate=mandate,
            status=PilotMandateBudgetReservation.Status.RESERVED,
        ).update(status=PilotMandateBudgetReservation.Status.RELEASED)
        return mandate


def begin_proposal_run(
    *,
    organization: Any,
    actor: Any,
    action_key: str,
    engine_key: str = "outbound_pipeline",
) -> EngineRun:
    normalized_engine_key = str(engine_key or "").strip()
    if not normalized_engine_key:
        raise ValueError("engine_key is required")
    # Pin the alias the same way the rest of this module does
    # (``terminate_pilot_mandate``/``create_pending_approval``): the create and
    # the root-episode save must resolve through the same accessor the caller's
    # atomic and bind use, never through a router default that can diverge from
    # them on a dedicated tenant. NO bind and NO unit here on purpose: the Aria
    # emitter owns the ONE bind point for this path, and a nested unit's exit
    # would write an empty ``app.org_id`` for the rest of the emitter's
    # transaction -- the silent-unbind class this slice repairs
    # (``runtime_event_store.py:59-66``).
    using = current_tenant_db_alias()
    run = EngineRun.objects.using(using).create(
        organization=organization,
        engine_key=normalized_engine_key,
        runtime_key="aria_deepagents",
        status=EngineRun.Status.RUNNING,
        safety_mode=EngineRun.SafetyMode.CONTRACT_GATED,
        initiated_by=actor,
        subject_id=action_key,
        episode_kind=EngineRun.EpisodeKind.PROPOSAL,
        started_at=timezone.now(),
    )
    run.root_episode_id = run.id
    run.save(using=using, update_fields=["root_episode_id", "updated_at"])
    return run


def _supersede_lock_key(*, organization_id: Any, principal_subject: str, slot: str) -> int:
    """A signed 64-bit advisory-lock key for one (organization, principal, slot)."""

    digest = canonical_request_hash(
        {
            "lock": "approval_supersede_slot",
            "organization_id": str(organization_id),
            "principal": str(principal_subject),
            "slot": slot,
        }
    )
    return int.from_bytes(bytes.fromhex(digest[:16]), "big", signed=True)


def _supersede_pending_on_slot(
    *,
    organization: Any,
    principal_subject: str,
    action_key: str,
    request: Mapping[str, Any],
    proposal_key: str,
) -> str:
    """Move the principal's pending episode on this proposal's slot to superseded.

    Runs inside ``create_pending_approval``'s bound atomic. A proposal with no
    slot supersedes nothing. A retry of the same proposal (same
    ``proposal_key``) supersedes nothing new: its own row is never a candidate,
    and it returns the id its first attempt recorded so the copy is stable.

    The transaction-scoped advisory lock serializes concurrent proposals on one
    (organization, principal, slot): a row lock alone lets two concurrent
    proposals each see no OTHER pending row under READ COMMITTED and both stay
    pending. Returns the superseded episode's id, or ``""``.
    """

    slot = approval_supersede_slot(action_key, request)
    if slot is None:
        return ""
    using = current_tenant_db_alias()
    existing = (
        ApprovalEpisode.objects.using(using)
        .filter(organization=organization, proposal_idempotency_key=proposal_key)
        .only("safe_summary")
        .first()
    )
    if existing is not None:
        return str((existing.safe_summary or {}).get("replaces_approval_id") or "")
    connection = connections[using]
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                [
                    _supersede_lock_key(
                        organization_id=organization.id,
                        principal_subject=principal_subject,
                        slot=slot,
                    )
                ],
            )
    candidates = (
        ApprovalEpisode.objects.using(using)
        .select_for_update()
        .filter(
            organization=organization,
            principal_subject=principal_subject,
            action_key=action_key,
            status=ApprovalEpisode.Status.PENDING,
        )
        .order_by("-created_at")
    )
    replaced = ""
    for episode in candidates:
        if approval_supersede_slot(episode.action_key, episode.capability_request) != slot:
            continue
        episode.status = ApprovalEpisode.Status.SUPERSEDED
        episode.version += 1
        episode.save(using=using, update_fields=["status", "version", "updated_at"])
        replaced = replaced or str(episode.id)
    return replaced


def create_pending_approval(
    *,
    context: CallContext,
    spec: CapabilityActionSpec,
    request: Mapping[str, Any],
    request_hash: str,
    idempotency_key: str,
    run: EngineRun,
    receipt: CapabilityInvocationReceipt,
) -> ApprovalEpisode:
    organization, actor = _actor_for_context(context)
    if run.organization_id != organization.id or run.episode_kind != EngineRun.EpisodeKind.PROPOSAL:
        raise AgenticPolicyDenied("proposal run mismatch", reason_code="proposal_run_mismatch")
    mandate_version = None
    authority_ref = getattr(context, "authority_ref", None)
    if authority_ref is not None and authority_ref.kind == "pilot_mandate":
        mandate_version = _load_mandate_authority(
            context=context,
            authority_ref=authority_ref,
            spec=spec,
            request_hash=request_hash,
            allow_checkpoint=True,
        ).mandate_version
    proposal_key = canonical_request_hash(
        {
            "organization_id": str(organization.id),
            "principal": context.principal.subject,
            "run_id": str(run.id),
            "action_key": spec.key,
            "action_version": spec.version,
            "request_hash": request_hash,
            "idempotency_key": idempotency_key,
        }
    )
    with transaction.atomic(using=current_tenant_db_alias()):
        # First statement of this owned atomic: bind ``app.org_id`` before the
        # policy decision, episode, run and receipt writes (the 14:02Z live
        # burst recorded all four firing ``txn=open`` with no bind). In the
        # door-driven chain the caller's first-statement bind already covers
        # this savepoint; binding here makes the atomic self-sufficient for any
        # future caller, and a same-organization rebind keeps the caller's own
        # liveness entry (``tenancy/rls.py``), so the enclosing bind survives.
        bind_organization_in_current_transaction(
            organization, using=current_tenant_db_alias()
        )
        replaces_approval_id = _supersede_pending_on_slot(
            organization=organization,
            principal_subject=context.principal.subject,
            action_key=spec.key,
            request=request,
            proposal_key=proposal_key,
        )
        policy = PolicyDecision.objects.create(
            organization=organization,
            run=run,
            engine_key=run.engine_key,
            policy_key="d20_episodic_approval",
            policy_category="approval",
            decision=PolicyDecision.Decision.REVIEW,
            reason_code="approval_required",
            input_summary={
                "action_key": spec.key,
                "action_version": spec.version,
                "request_hash": request_hash,
            },
            output_summary={"status": EngineRun.Status.PENDING_APPROVAL},
            decided_by="command_center_policy",
        )
        episode, created = ApprovalEpisode.objects.get_or_create(
            organization=organization,
            proposal_idempotency_key=proposal_key,
            defaults={
                "principal_kind": "user",
                "principal_subject": context.principal.subject,
                "action_key": spec.key,
                "action_version": spec.version,
                "capability_request": dict(request),
                "request_hash": request_hash,
                "safe_summary": _safe_approval_summary(
                    spec,
                    request,
                    request_hash,
                    organization=organization,
                    actor=actor,
                    replaces_approval_id=replaces_approval_id,
                ),
                "proposal_run": run,
                "proposal_receipt": receipt,
                "mandate_version": mandate_version,
                "expires_at": timezone.now() + timedelta(hours=24),
            },
        )
        if not created and (
            episode.request_hash != request_hash
            or episode.action_key != spec.key
            or episode.action_version != spec.version
        ):
            raise AgenticPolicyDenied(
                "proposal idempotency conflict",
                reason_code="proposal_idempotency_conflict",
            )
        run.status = EngineRun.Status.PENDING_APPROVAL
        run.terminal_reason = "approval_required"
        run.completed_at = timezone.now()
        run.save(
            update_fields=["status", "terminal_reason", "completed_at", "updated_at"]
        )
        receipt.status = CapabilityInvocationReceipt.Status.PENDING_APPROVAL
        receipt.policy_decision = policy
        receipt.approval_episode = episode
        receipt.save(
            update_fields=[
                "status",
                "policy_decision",
                "approval_episode",
                "updated_at",
            ]
        )
        return episode


def approval_required_payload(episode: ApprovalEpisode) -> dict[str, Any]:
    always_approve = approval_supports_always_approve(episode.action_key)
    return {
        "status": EngineRun.Status.PENDING_APPROVAL,
        "episode": {
            "id": str(episode.id),
            "version": episode.version,
            "status": EngineRun.Status.PENDING_APPROVAL,
            "terminal": True,
            "root_episode_id": str(episode.proposal_run.root_episode_id),
        },
        "approval": {
            "id": str(episode.id),
            "version": episode.version,
            "expires_at": episode.expires_at.isoformat(),
            "summary": dict(episode.safe_summary or {}),
            "actions": ["approve", "reject"]
            + (["always_approve"] if always_approve else []),
            "always_approve": always_approve,
        },
    }


# Every Knowledge approval requires a decision on the submitted revision.
_ALWAYS_APPROVE_ACTIONS: frozenset[str] = frozenset()


def approval_supports_always_approve(action_key: str) -> bool:
    return str(action_key or "").strip() in _ALWAYS_APPROVE_ACTIONS


def remembered_always_approve(
    *,
    organization_id: Any,
    principal_subject: str,
    action_key: str,
) -> bool:
    """Whether this exact org+user+action recorded a standing Always approve grant."""

    normalized_action = str(action_key or "").strip()
    normalized_subject = str(principal_subject or "").strip()
    if not normalized_action or not normalized_subject:
        return False
    if not approval_supports_always_approve(normalized_action):
        return False
    if not str(organization_id or "").strip():
        # RULING 1: an absent organization must never read as "no standing
        # grant". This read opens no transaction, so unbound it matches nothing
        # and returns ``False`` -- and the caller reads that as the operator
        # having no grant, silently DENYING a recorded Always approve. Refuse
        # instead of answering a question the scope cannot support.
        raise ValueError(
            "remembered_always_approve requires a non-empty organization"
        )
    return (
        ApprovalPreference.objects.using(current_tenant_db_alias())
        .filter(
            organization_id=organization_id,
            principal_subject=normalized_subject,
            action_key=normalized_action,
            decision=ApprovalPreference.Decision.ALWAYS_APPROVE,
        )
        .exists()
    )


def remember_always_approve(
    *,
    organization: Any,
    principal_subject: str,
    action_key: str,
) -> ApprovalPreference:
    """Upsert the standing grant; repeated Always approve decisions converge."""

    normalized_action = str(action_key or "").strip()
    normalized_subject = str(principal_subject or "").strip()
    if not normalized_action or not normalized_subject:
        raise ValueError("always approve requires a principal and an action")
    preference, _created = ApprovalPreference.objects.using(
        current_tenant_db_alias()
    ).update_or_create(
        organization=organization,
        principal_subject=normalized_subject,
        action_key=normalized_action,
        defaults={"decision": ApprovalPreference.Decision.ALWAYS_APPROVE},
    )
    return preference


def _load_mandate_authority(
    *,
    context: CallContext,
    authority_ref: Any,
    spec: CapabilityActionSpec | None,
    request_hash: str = "",
    receipt: CapabilityInvocationReceipt | None = None,
    budget: Mapping[str, int] | None = None,
    allow_checkpoint: bool = False,
) -> AuthorityDecision:
    organization, actor = _actor_for_context(context)
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: the mandate lock, the budget
        # reservation reads and the reservation create below are org-scoped
        # ledger writes. The door's bind covers the request-shaped caller, but
        # the worker re-validation path reaches this leg inside the task
        # substrate alone, and the atomic must hold its own bind to stay
        # correct when either cover is absent.
        bind_organization_in_current_transaction(organization, using=using)
        mandate = (
            PilotMandate.objects.using(using)
            .select_for_update()
            .filter(organization=organization, id=authority_ref.authority_id)
            .first()
        )
        if mandate is None:
            raise AgenticPolicyDenied("mandate not found", reason_code="mandate_not_found")
        version = (
            PilotMandateVersion.objects.filter(
                organization=organization,
                mandate=mandate,
                version=authority_ref.authority_version,
            )
            .first()
        )
        membership = _current_linked_membership(organization=organization, actor=actor)
        if (
            mandate.principal_kind != "user"
            or mandate.principal_subject != context.principal.subject
            or mandate.membership_id != membership.membership_id
            or (
                version is not None
                and version.membership_id != membership.membership_id
            )
        ):
            raise AgenticPolicyDenied(
                "mandate principal or Membership mismatch",
                reason_code="mandate_principal_mismatch",
            )
        if mandate.status != PilotMandate.Status.ACTIVE:
            raise AgenticPolicyDenied(
                "mandate is not active",
                reason_code=f"mandate_{mandate.status}",
            )
        if version is None or mandate.current_version != version.version:
            raise AgenticPolicyDenied(
                "mandate version is not current",
                reason_code="mandate_version_stale",
            )
        if version.expires_at <= timezone.now():
            raise AgenticPolicyDenied("mandate expired", reason_code="mandate_expired")
        if spec is None:
            return AuthorityDecision(mandate_version=version)
        allowed = {
            (str(row.get("key")), int(row.get("version", 0)))
            for row in version.allowed_actions
            if isinstance(row, Mapping)
        }
        if (spec.key, spec.version) not in allowed:
            raise AgenticPolicyDenied(
                "action is outside mandate scope",
                reason_code="mandate_scope_denied",
            )
        if _risk_for_spec(spec) > version.risk_ceiling:
            raise AgenticPolicyDenied(
                "action exceeds mandate risk ceiling",
                reason_code="mandate_risk_denied",
            )
        if (
            spec.key in set(version.approval_checkpoints or [])
            and not allow_checkpoint
        ):
            raise AgenticPolicyDenied(
                "action requires a new approval episode",
                reason_code="mandate_checkpoint_required",
            )
        reservation = None
        if receipt is not None:
            units = dict(budget or {})
            time_units = max(0, int(units.get("time", 0)))
            cost_units = max(0, int(units.get("cost", 0)))
            effect_units = max(
                0,
                int(units.get("effect", 1 if spec.effect != "read" else 0)),
            )
            reservation_key = receipt.idempotency_key or str(receipt.receipt_id)
            existing = PilotMandateBudgetReservation.objects.filter(
                mandate_version=version,
                idempotency_key=reservation_key,
            ).first()
            if existing is not None:
                if (
                    existing.request_hash != request_hash
                    or existing.action_key != spec.key
                    or existing.action_version != spec.version
                ):
                    raise AgenticPolicyDenied(
                        "budget reservation idempotency conflict",
                        reason_code="budget_idempotency_conflict",
                    )
                reservation = existing
            else:
                totals = (
                    PilotMandateBudgetReservation.objects.filter(
                        mandate_version=version,
                        status__in=[
                            PilotMandateBudgetReservation.Status.RESERVED,
                            PilotMandateBudgetReservation.Status.COMMITTED,
                        ],
                    ).aggregate(
                        time=Sum("time_units"),
                        cost=Sum("cost_units"),
                        effect=Sum("effect_units"),
                    )
                )
                if (
                    int(totals["time"] or 0) + time_units > version.time_budget_seconds
                    or int(totals["cost"] or 0) + cost_units
                    > version.cost_budget_microunits
                    or int(totals["effect"] or 0) + effect_units > version.effect_budget
                ):
                    raise AgenticPolicyDenied(
                        "mandate budget exhausted",
                        reason_code="mandate_budget_exhausted",
                    )
                reservation = PilotMandateBudgetReservation.objects.create(
                    organization=organization,
                    mandate_version=version,
                    idempotency_key=reservation_key,
                    action_key=spec.key,
                    action_version=spec.version,
                    request_hash=request_hash,
                    time_units=time_units,
                    cost_units=cost_units,
                    effect_units=effect_units,
                    capability_receipt=receipt,
                )
            receipt.mandate_version = version
            receipt.save(update_fields=["mandate_version", "updated_at"])
        return AuthorityDecision(mandate_version=version, reservation=reservation)


def resolve_pilot_authority_ref(
    *,
    context: CallContext,
    mandate_id: Any,
    mandate_version: Any,
) -> Any:
    """Validate a user-selected pilot authority before exposing it to agent tools."""

    from task_outbox.contracts import AuthorityRef

    try:
        version = int(mandate_version)
    except (TypeError, ValueError) as exc:
        raise AgenticPolicyDenied(
            "pilot mandate version is required",
            reason_code="mandate_version_required",
        ) from exc
    reference = AuthorityRef(
        kind="pilot_mandate",
        authority_id=mandate_id,
        authority_version=version,
    )
    _load_mandate_authority(
        context=context,
        authority_ref=reference,
        spec=None,
    )
    return reference


def select_current_pilot_mandate(
    *,
    context: CallContext,
    selector: Mapping[str, Any] | None = None,
) -> PilotMandateVersion:
    """Resolve the one current authority selected by the authenticated operator."""

    organization, actor = _actor_for_context(context)
    membership = _current_linked_membership(organization=organization, actor=actor)
    rows = PilotMandateVersion.objects.select_related("mandate").filter(
        organization=organization,
        mandate__principal_subject=context.principal.subject,
        mandate__membership_id=membership.membership_id,
        membership_id=membership.membership_id,
        mandate__status=PilotMandate.Status.ACTIVE,
        mandate__current_version=F("version"),
        expires_at__gt=timezone.now(),
    )
    if selector is not None:
        if set(selector) != {"id", "version"}:
            raise AgenticPolicyDenied(
                "pilot selector requires exactly id and version",
                reason_code="mandate_selector_invalid",
            )
        rows = rows.filter(
            mandate_id=selector["id"],
            version=selector["version"],
        )
        selected = rows.first()
        if selected is None:
            raise AgenticPolicyDenied(
                "selected pilot mandate is unavailable",
                reason_code="mandate_selector_unavailable",
            )
        return selected
    matches = list(rows[:2])
    if not matches:
        raise AgenticPolicyDenied(
            "agent-led mode requires an active pilot mandate",
            reason_code="pilot_mandate_required",
        )
    if len(matches) > 1:
        raise AgenticPolicyDenied(
            "select one active pilot mandate before using agent-led mode",
            reason_code="pilot_mandate_selection_required",
        )
    return matches[0]


def pilot_action_requires_checkpoint(
    *,
    context: CallContext,
    spec: CapabilityActionSpec,
) -> bool:
    authority_ref = getattr(context, "authority_ref", None)
    if authority_ref is None or authority_ref.kind != "pilot_mandate":
        return False
    decision = _load_mandate_authority(
        context=context,
        authority_ref=authority_ref,
        spec=spec,
        allow_checkpoint=True,
    )
    return spec.key in set(decision.mandate_version.approval_checkpoints or [])


def _load_approval_authority(
    *,
    context: CallContext,
    authority_ref: Any,
    spec: CapabilityActionSpec | None,
    request_hash: str = "",
    receipt: CapabilityInvocationReceipt | None = None,
    allow_admitted_async: bool = False,
) -> AuthorityDecision:
    organization, _ = _actor_for_context(context)
    episode = (
        ApprovalEpisode.objects.select_related("proposal_run", "mandate_version")
        .filter(
            organization=organization,
            id=authority_ref.authority_id,
            version=authority_ref.authority_version,
        )
        .first()
    )
    if episode is None:
        raise AgenticPolicyDenied("approval episode not found", reason_code="approval_not_found")
    if episode.principal_subject != context.principal.subject:
        raise AgenticPolicyDenied(
            "approval principal mismatch",
            reason_code="approval_principal_mismatch",
        )
    executable_statuses = {
        ApprovalEpisode.Status.APPROVED,
        ApprovalEpisode.Status.EXECUTING,
    }
    if allow_admitted_async:
        executable_statuses.add(ApprovalEpisode.Status.COMPLETED)
    if episode.status not in executable_statuses:
        raise AgenticPolicyDenied(
            "approval is not executable",
            reason_code=f"approval_{episode.status}",
        )
    if episode.expires_at <= timezone.now():
        raise AgenticPolicyDenied("approval expired", reason_code="approval_expired")
    if spec is not None and (
        episode.action_key != spec.key
        or episode.action_version != spec.version
        or episode.request_hash != request_hash
    ):
        raise AgenticPolicyDenied(
            "approval action or request mismatch",
            reason_code="approval_request_mismatch",
        )
    mandate_decision = None
    if episode.mandate_version_id is not None and spec is not None:
        from task_outbox.contracts import AuthorityRef

        mandate_decision = _load_mandate_authority(
            context=context,
            authority_ref=AuthorityRef(
                kind="pilot_mandate",
                authority_id=episode.mandate_version.mandate_id,
                authority_version=episode.mandate_version.version,
            ),
            spec=spec,
            request_hash=request_hash,
            receipt=receipt,
            allow_checkpoint=True,
        )
    if receipt is not None:
        receipt.approval_episode = episode
        receipt.mandate_version = episode.mandate_version
        receipt.save(
            update_fields=["approval_episode", "mandate_version", "updated_at"]
        )
    return AuthorityDecision(
        approval_episode=episode,
        mandate_version=episode.mandate_version,
        reservation=(
            mandate_decision.reservation
            if mandate_decision is not None
            else None
        ),
    )


def authorize_capability_invocation(
    *,
    context: CallContext,
    spec: CapabilityActionSpec,
    request: Mapping[str, Any],
    request_hash: str,
    idempotency_key: str,
    run: EngineRun | None,
    receipt: CapabilityInvocationReceipt,
    policy_context: Mapping[str, Any] | None,
) -> AuthorityDecision:
    policy = dict(policy_context or {})
    if policy.get("approval_required"):
        if run is None:
            raise AgenticPolicyDenied(
                "approval proposal requires a run",
                reason_code="proposal_run_required",
            )
        episode = create_pending_approval(
            context=context,
            spec=spec,
            request=request,
            request_hash=request_hash,
            idempotency_key=idempotency_key,
            run=run,
            receipt=receipt,
        )
        return AuthorityDecision(
            pending_result=approval_required_payload(episode),
            approval_episode=episode,
        )
    authority_ref = getattr(context, "authority_ref", None)
    if authority_ref is None:
        return AuthorityDecision()
    if authority_ref.kind == "pilot_mandate":
        return _load_mandate_authority(
            context=context,
            authority_ref=authority_ref,
            spec=spec,
            request_hash=request_hash,
            receipt=receipt,
            budget=policy.get("budget"),
        )
    if authority_ref.kind == "approval_episode":
        return _load_approval_authority(
            context=context,
            authority_ref=authority_ref,
            spec=spec,
            request_hash=request_hash,
            receipt=receipt,
        )
    raise AgenticPolicyDenied("unknown authority kind", reason_code="authority_kind_unknown")


def finalize_authority_invocation(
    *,
    decision: AuthorityDecision,
    receipt: CapabilityInvocationReceipt,
    succeeded: bool,
) -> None:
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: the finalizer runs from the
        # door's tail AND from the worker substrate, so no caller's bind is
        # guaranteed to be live here. The receipt's organization is the only
        # scope these ledger writes may run under.
        bind_organization_in_current_transaction(
            receipt.organization_id, using=using
        )
        if decision.reservation is not None:
            reservation = (
                PilotMandateBudgetReservation.objects.using(using)
                .select_for_update()
                .filter(id=decision.reservation.id)
                .first()
            )
            if reservation is not None:
                reservation.status = (
                    PilotMandateBudgetReservation.Status.COMMITTED
                    if succeeded
                    else PilotMandateBudgetReservation.Status.RELEASED
                )
                reservation.capability_receipt = receipt
                reservation.save(
                    update_fields=["status", "capability_receipt", "updated_at"]
                )
        if decision.approval_episode is not None and decision.pending_result is None:
            episode = ApprovalEpisode.objects.using(using).select_for_update().get(
                id=decision.approval_episode.id
            )
            episode.status = (
                ApprovalEpisode.Status.COMPLETED
                if succeeded
                else ApprovalEpisode.Status.FAILED
            )
            episode.effect_receipt = receipt
            if episode.resolution_run_id:
                run = EngineRun.objects.using(using).select_for_update().get(
                    id=episode.resolution_run_id
                )
                run.status = (
                    EngineRun.Status.COMPLETED if succeeded else EngineRun.Status.FAILED
                )
                run.terminal_reason = "effect_verified" if succeeded else "effect_failed"
                run.completed_at = timezone.now()
                run.save(
                    update_fields=[
                        "status",
                        "terminal_reason",
                        "completed_at",
                        "updated_at",
                    ]
                )
            episode.save(update_fields=["status", "effect_receipt", "updated_at"])
        if not succeeded:
            _apply_pilot_stop_condition(
                decision.mandate_version,
                condition="on_any_failure",
                terminal_reason="stop_condition_on_any_failure",
            )


def validate_pre_effect_authority(context: Any) -> None:
    """TaskOutbox callback: re-read current authority immediately before effect."""

    from task_outbox.authority import AuthorityValidationDenied

    try:
        authority_ref = context.authority_ref
        call_context = CallContext(
            org_id=context.org_id,
            principal=context.principal,
            authority_ref=authority_ref,
        )
        organization, actor = _actor_for_context(call_context)
        spec = get_capability_action_spec(
            context.action_key,
            context.action_version,
        )
        from .capabilities import discover_capability_actions

        hierarchy = discover_capability_actions(call_context, include_schemas=False)
        authorized = any(
            str(action.get("key") or "") == spec.key
            and int(action.get("version") or 0) == spec.version
            for module in hierarchy.get("modules", [])
            for capability in module.get("capabilities", [])
            for action in capability.get("actions", [])
        )
        if not authorized:
            raise AgenticPolicyDenied(
                "capability is no longer authorized",
                reason_code="capability_authority_revoked",
            )
        receipt = CapabilityInvocationReceipt.objects.filter(
            organization_id=context.org_id,
            receipt_id=context.capability_receipt_id,
            action_key=spec.key,
            action_version=spec.version,
            request_hash=context.request_hash,
            status=CapabilityInvocationReceipt.Status.PENDING,
        ).first()
        if receipt is None:
            raise AgenticPolicyDenied(
                "capability receipt binding is invalid",
                reason_code="effect_receipt_binding_invalid",
            )
        from .capabilities import _get_capability, resolve_feature_gate

        capability = _get_capability(spec.module_key, spec.capability_key)
        requires_engine = spec.action in capability.engine_required_actions
        feature_gate = resolve_feature_gate(
            organization=organization,
            actor=actor,
            module_key=spec.module_key,
            engine_key=(
                receipt.run.engine_key
                if requires_engine and receipt.run_id
                else ""
            ),
            action="read" if spec.action == "read" else "write",
            require_engine_context=requires_engine,
        )
        if not feature_gate.allowed:
            raise AgenticPolicyDenied(
                "capability feature gate is no longer allowed",
                reason_code=str(feature_gate.reason_code or "feature_gate_denied"),
            )
        if authority_ref.kind == "pilot_mandate":
            decision = _load_mandate_authority(
                context=call_context,
                authority_ref=authority_ref,
                spec=spec,
                request_hash=context.request_hash,
            )
            reservation = PilotMandateBudgetReservation.objects.filter(
                id=context.budget_reservation_id,
                organization_id=context.org_id,
                mandate_version=decision.mandate_version,
                action_key=spec.key,
                action_version=spec.version,
                request_hash=context.request_hash,
                capability_receipt=receipt,
                status=PilotMandateBudgetReservation.Status.RESERVED,
            ).first()
            if reservation is None:
                raise AgenticPolicyDenied(
                    "pilot budget reservation binding is invalid",
                    reason_code="pilot_budget_binding_invalid",
                )
            return
        if authority_ref.kind == "approval_episode":
            decision = _load_approval_authority(
                context=call_context,
                authority_ref=authority_ref,
                spec=spec,
                request_hash=context.request_hash,
                allow_admitted_async=True,
            )
            if receipt.approval_episode_id != authority_ref.authority_id:
                raise AgenticPolicyDenied(
                    "approval receipt binding is invalid",
                    reason_code="approval_receipt_binding_invalid",
                )
            if decision.mandate_version is not None:
                reservation = PilotMandateBudgetReservation.objects.filter(
                    id=context.budget_reservation_id,
                    mandate_version=decision.mandate_version,
                    capability_receipt=receipt,
                    request_hash=context.request_hash,
                    status=PilotMandateBudgetReservation.Status.RESERVED,
                ).first()
                if reservation is None:
                    raise AgenticPolicyDenied(
                        "approval budget reservation binding is invalid",
                        reason_code="approval_budget_binding_invalid",
                    )
            return
        raise AgenticPolicyDenied(
            "unknown authority kind",
            reason_code="authority_kind_unknown",
        )
    except AgenticPolicyDenied as exc:
        if context.authority_ref.kind == "pilot_mandate":
            _apply_authority_denial_stop(
                context=CallContext(
                    org_id=context.org_id,
                    principal=context.principal,
                    authority_ref=context.authority_ref,
                ),
                authority_ref=context.authority_ref,
                reason_code=exc.reason_code,
            )
        elif context.authority_ref.kind == "approval_episode":
            with transaction.atomic(using=current_tenant_db_alias()):
                # First statement of this owned atomic: the denial stop below
                # writes the mandate and reservation ledgers on a worker path
                # where no other bind may be live.
                bind_organization_in_current_transaction(
                    context.org_id, using=current_tenant_db_alias()
                )
                episode = ApprovalEpisode.objects.select_related(
                    "mandate_version"
                ).filter(
                    organization_id=context.org_id,
                    id=context.authority_ref.authority_id,
                ).first()
                if episode is not None:
                    _apply_pilot_stop_condition(
                        episode.mandate_version,
                        condition="on_policy_denial",
                        terminal_reason=f"stop_condition_{exc.reason_code}",
                    )
        _record_pre_effect_denial(context=context, reason_code=exc.reason_code)
        raise AuthorityValidationDenied(reason_code=exc.reason_code) from exc


def _record_pre_effect_denial(*, context: Any, reason_code: str) -> None:
    """Release reserved authority and retain the worker denial as a terminal receipt."""

    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: the denial receipt, the episode
        # and the run writes below are the terminal record of a refused worker
        # effect -- the one path that must never itself run unbound, or the
        # denial is lost on flip day exactly when it matters most.
        bind_organization_in_current_transaction(context.org_id, using=using)
        reservation = None
        if context.budget_reservation_id is not None:
            reservation = (
                PilotMandateBudgetReservation.objects.using(using)
                .select_for_update()
                .filter(
                    id=context.budget_reservation_id,
                    status=PilotMandateBudgetReservation.Status.RESERVED,
                )
                .first()
            )
            if reservation is not None:
                reservation.status = PilotMandateBudgetReservation.Status.RELEASED
                reservation.save(update_fields=["status", "updated_at"])
        receipt = CapabilityInvocationReceipt.objects.using(using).select_for_update().filter(
            organization_id=context.org_id,
            receipt_id=context.capability_receipt_id,
            status=CapabilityInvocationReceipt.Status.PENDING,
        ).first()
        if receipt is None:
            return
        receipt.status = CapabilityInvocationReceipt.Status.DENIED
        payload = dict(receipt.receipt_payload or {})
        payload["status"] = CapabilityInvocationReceipt.Status.DENIED
        payload["reason_code"] = reason_code
        receipt.receipt_payload = payload
        receipt.save(update_fields=["status", "receipt_payload", "updated_at"])
        if receipt.approval_episode_id:
            episode = ApprovalEpisode.objects.using(using).select_for_update().get(
                id=receipt.approval_episode_id
            )
            if episode.status == ApprovalEpisode.Status.EXECUTING:
                episode.status = ApprovalEpisode.Status.DENIED
                episode.save(update_fields=["status", "updated_at"])
        if receipt.run_id:
            run = EngineRun.objects.using(using).select_for_update().get(id=receipt.run_id)
            if run.status in {EngineRun.Status.RUNNING, EngineRun.Status.PENDING_APPROVAL}:
                run.status = EngineRun.Status.CANCELLED
                run.terminal_reason = reason_code[:120]
                run.completed_at = timezone.now()
                run.save(
                    update_fields=[
                        "status",
                        "terminal_reason",
                        "completed_at",
                        "updated_at",
                    ]
                )


def register_pre_effect_authority_validators() -> None:
    from task_outbox.authority import (
        register_post_effect_authority_finalizer,
        register_pre_effect_authority_validator,
    )

    register_pre_effect_authority_validator("pilot_mandate", validate_pre_effect_authority)
    register_pre_effect_authority_validator("approval_episode", validate_pre_effect_authority)
    register_post_effect_authority_finalizer(
        "pilot_mandate",
        finalize_post_effect_authority,
    )
    register_post_effect_authority_finalizer(
        "approval_episode",
        finalize_post_effect_authority,
    )


def finalize_post_effect_authority(context: Any, outcome: Any) -> None:
    """Commit authority lineage only after the durable worker effect succeeds."""

    from task_outbox.authority import AuthorityEffectOutcome

    if outcome != AuthorityEffectOutcome.SUCCEEDED:
        raise ValueError("unsupported authority effect outcome")
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: the committed receipt, the
        # episode lineage and the step writes below close a succeeded worker
        # effect; the substrate's bind covers the request-shaped caller today,
        # and the atomic holds its own bind so that cover is not load-bearing.
        bind_organization_in_current_transaction(context.org_id, using=using)
        receipt = CapabilityInvocationReceipt.objects.using(using).select_for_update().get(
            organization_id=context.org_id,
            receipt_id=context.capability_receipt_id,
            action_key=context.action_key,
            action_version=context.action_version,
            request_hash=context.request_hash,
            status=CapabilityInvocationReceipt.Status.PENDING,
        )
        reservation = None
        if context.budget_reservation_id is not None:
            reservation = (
                PilotMandateBudgetReservation.objects.using(using)
                .select_for_update()
                .get(
                    id=context.budget_reservation_id,
                    capability_receipt=receipt,
                    status=PilotMandateBudgetReservation.Status.RESERVED,
                )
            )
        episode = None
        if context.authority_ref.kind == "approval_episode":
            episode = ApprovalEpisode.objects.using(using).select_for_update().get(
                organization_id=context.org_id,
                id=context.authority_ref.authority_id,
                version=context.authority_ref.authority_version,
            )
        receipt.status = CapabilityInvocationReceipt.Status.SUCCEEDED
        payload = dict(receipt.receipt_payload or {})
        payload["status"] = CapabilityInvocationReceipt.Status.SUCCEEDED
        receipt.receipt_payload = payload
        receipt.save(update_fields=["status", "receipt_payload", "updated_at"])
        finalize_authority_invocation(
            decision=AuthorityDecision(
                mandate_version=(
                    reservation.mandate_version if reservation is not None else None
                ),
                approval_episode=episode,
                reservation=reservation,
            ),
            receipt=receipt,
            succeeded=True,
        )
        if receipt.run_id and receipt.step_key:
            from .models import EngineRunStep

            step = EngineRunStep.objects.using(using).select_for_update().filter(
                run=receipt.run,
                step_key=receipt.step_key,
            ).first()
            if step is not None:
                step.status = EngineRunStep.Status.COMPLETED
                step.output_summary = {
                    "capability_receipt": dict(receipt.receipt_payload or {}),
                }
                step.save(
                    update_fields=["status", "output_summary", "updated_at"]
                )


_REPLACED_OR_LAPSED_STATUSES = frozenset(
    {ApprovalEpisode.Status.SUPERSEDED, ApprovalEpisode.Status.EXPIRED}
)


def _normalized_rejection_reason_code(value: Any, *, decision: str) -> str:
    """The normalized code a coded rejection carries; blank for an uncoded decision.

    The free-text ``reason`` stays the operator's own words. The code is the
    machine-readable taxonomy, so it is normalized here once (trim, lower) and
    validated against the closed set: an unknown code is a configuration error,
    and only a rejection may carry one. A non-string value is an error rather
    than an empty code, so ``false`` or ``0`` cannot pass as "uncoded".
    """

    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("rejection_reason_code must be a string")
    code = value.strip().lower()
    if not code:
        return ""
    if decision != "reject":
        raise ValueError("rejection_reason_code is only valid for a rejection")
    if code not in PILOT_REJECTION_REASON_CODES:
        raise ValueError("unsupported rejection_reason_code: " + code)
    return code


def resolve_approval_episode(
    *,
    context: CallContext,
    approval_id: str,
    decision: str,
    expected_version: int,
    idempotency_key: str,
    reason: str = "",
    rejection_reason_code: Any = "",
) -> ApprovalEpisode:
    organization, actor = _actor_for_context(context)
    normalized = str(decision or "").strip().lower()
    if normalized not in {"approve", "reject", "always_approve"}:
        raise ValueError("decision must be approve, reject, or always_approve")
    if not idempotency_key:
        raise ValueError("idempotency_key is required")
    normalized_rejection_code = _normalized_rejection_reason_code(
        rejection_reason_code, decision=normalized
    )
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: bind ``app.org_id`` before the
        # locked episode read. Every later save in this block -- the episode
        # UPDATE whose immutable-check read fires at ``ApprovalEpisode.save``
        # (``models.py``), the resolution run create, the standing Always
        # approve grant -- is an org-scoped ledger write, and the resolution
        # path is reachable from worker legs where no caller bind is live.
        bind_organization_in_current_transaction(organization, using=using)
        episode = (
            ApprovalEpisode.objects.using(using)
            .select_for_update()
            .select_related("proposal_run")
            .filter(organization=organization, id=approval_id)
            .first()
        )
        if episode is None:
            raise AgenticPolicyDenied("approval not found", reason_code="approval_not_found")
        if episode.principal_subject != context.principal.subject:
            raise AgenticPolicyDenied(
                "approval principal mismatch",
                reason_code="approval_principal_mismatch",
            )
        if normalized == "always_approve" and not approval_supports_always_approve(
            episode.action_key
        ):
            raise AgenticPolicyDenied(
                "always approve is not available for this action",
                reason_code="always_approve_unavailable",
            )
        if normalized == "always_approve" and episode.decision == "approve":
            # The plain approve already resolved this episode. Always approve
            # then records the standing grant only: no effect re-runs and no
            # governed episode field changes.
            if episode.status not in {
                ApprovalEpisode.Status.APPROVED,
                ApprovalEpisode.Status.EXECUTING,
                ApprovalEpisode.Status.COMPLETED,
            }:
                raise AgenticPolicyDenied(
                    "approval already resolved",
                    reason_code="approval_already_resolved",
                )
            if episode.version != expected_version:
                raise AgenticPolicyDenied(
                    "approval version is stale",
                    reason_code="approval_version_stale",
                )
            remember_always_approve(
                organization=organization,
                principal_subject=episode.principal_subject,
                action_key=episode.action_key,
            )
            return episode
        # A same-key retry of an approve whose effect never reached a receipt
        # (the first request was cut off mid-effect: gateway timeout, worker
        # death) re-drives the effect. The effect idempotency key below is
        # derived from the decision key, so the capability door returns the
        # stored receipt instead of repeating a committed effect.
        redrive = False
        if episode.decision_idempotency_key:
            if (
                episode.decision_idempotency_key != idempotency_key
                or episode.decision != normalized
            ):
                raise AgenticPolicyDenied(
                    "approval already resolved",
                    reason_code="approval_already_resolved",
                )
            redrive = (
                episode.decision == "approve"
                and episode.effect_receipt_id is None
                and episode.status
                in {ApprovalEpisode.Status.APPROVED, ApprovalEpisode.Status.EXECUTING}
            )
            if not redrive:
                return episode
            resolution = episode.resolution_run
        elif episode.status in _REPLACED_OR_LAPSED_STATUSES:
            # Status before version: a client holding the pre-supersede version
            # must learn the review was replaced or lapsed, not that its copy is
            # stale (which would invite a refetch-and-retry of a dead review).
            raise AgenticPolicyDenied(
                "approval is not pending",
                reason_code=f"approval_{episode.status}",
            )
        elif episode.version != expected_version:
            raise AgenticPolicyDenied(
                "approval version is stale",
                reason_code="approval_version_stale",
            )
        elif episode.status != ApprovalEpisode.Status.PENDING:
            raise AgenticPolicyDenied(
                "approval is not pending",
                reason_code=f"approval_{episode.status}",
            )
        # A raise inside this atomic would roll the lapse back and leave the
        # review pending forever, so the refusal is raised after the block.
        lapsed = not redrive and episode.expires_at <= timezone.now()
        if not redrive and not lapsed:
            approved = normalized in {"approve", "always_approve"}
            resolution = EngineRun.objects.create(
                organization=organization,
                engine_key=episode.proposal_run.engine_key,
                runtime_key="aria_deepagents",
                status=(
                    EngineRun.Status.RUNNING if approved else EngineRun.Status.CANCELLED
                ),
                safety_mode=episode.proposal_run.safety_mode,
                initiated_by=actor,
                subject_id=episode.action_key,
                root_episode_id=episode.proposal_run.root_episode_id,
                parent_run=episode.proposal_run,
                episode_kind=EngineRun.EpisodeKind.RESOLUTION,
                terminal_reason="" if approved else "operator_rejected",
                started_at=timezone.now(),
                completed_at=None if approved else timezone.now(),
                # The resolution metadata carries the coded taxonomy beside the
                # operator's free text in ``decision_reason``. It is written in
                # the same transaction as the decision it classifies, so a
                # rejection can never read back without the code it recorded.
                metadata=(
                    {"rejection_reason_code": normalized_rejection_code}
                    if normalized_rejection_code
                    else {}
                ),
            )
            # The episode decision domain stays approve|reject; the Always approve
            # grant is recorded in ApprovalPreference, not in a governed field.
            episode.decision = "approve" if approved else "reject"
            episode.decision_idempotency_key = idempotency_key
            episode.decision_reason = str(reason or "")
            episode.decided_by = actor
            episode.decided_at = timezone.now()
            episode.resolution_run = resolution
            episode.version += 1
            episode.status = (
                ApprovalEpisode.Status.APPROVED
                if approved
                else ApprovalEpisode.Status.REJECTED
            )
            episode.save(
                update_fields=[
                    "decision",
                    "decision_idempotency_key",
                    "decision_reason",
                    "decided_by",
                    "decided_at",
                    "resolution_run",
                    "version",
                    "status",
                    "updated_at",
                ]
            )
            if normalized == "always_approve":
                remember_always_approve(
                    organization=organization,
                    principal_subject=episode.principal_subject,
                    action_key=episode.action_key,
                )
            if normalized == "reject":
                _apply_pilot_stop_condition(
                    episode.mandate_version,
                    condition="on_approval_rejection",
                    terminal_reason="stop_condition_on_approval_rejection",
                )
                return episode
        if not lapsed:
            episode.status = ApprovalEpisode.Status.EXECUTING
            episode.save(update_fields=["status", "updated_at"])
    if lapsed:
        expire_lapsed_approval_episode(context=context, approval_id=approval_id)
        raise AgenticPolicyDenied("approval expired", reason_code="approval_expired")

    from task_outbox.contracts import AuthorityRef

    from .capabilities import capability_invoke

    authority_context = CallContext(
        org_id=context.org_id,
        principal=context.principal,
        authority_ref=AuthorityRef(
            kind="approval_episode",
            authority_id=episode.id,
            authority_version=episode.version,
        ),
    )
    try:
        outcome = capability_invoke(
            authority_context,
            episode.action_key,
            dict(episode.capability_request),
            version=episode.action_version,
            idempotency_key=f"approval:{episode.id}:{idempotency_key}",
            run=resolution,
            step_key="approved_capability",
        )
    except Exception:
        if redrive:
            # The first attempt may still own the effect; a retry that cannot
            # take it over must not mark that attempt's episode failed.
            raise
        with transaction.atomic(using=using):
            # First statement of this owned atomic: the failure bookkeeping
            # below records the DENIAL -- the one path that must never itself
            # run unbound, or the failed resolution is lost on flip day.
            bind_organization_in_current_transaction(organization, using=using)
            locked = ApprovalEpisode.objects.using(using).select_for_update().get(id=episode.id)
            locked.status = ApprovalEpisode.Status.FAILED
            locked.save(update_fields=["status", "updated_at"])
            resolution.status = EngineRun.Status.FAILED
            resolution.terminal_reason = "approved_effect_failed"
            resolution.completed_at = timezone.now()
            resolution.save(
                update_fields=["status", "terminal_reason", "completed_at", "updated_at"]
            )
        raise
    # The completion tail runs AFTER the resolution atomic and AFTER the door's
    # own atomic, so no bind from either survives here: open one owned atomic
    # for the readback and the effect-receipt save rather than leaving the
    # terminal episode UPDATE unbound (the ``ApprovalEpisode.save``
    # immutable-check read fires on it).
    with transaction.atomic(using=using):
        bind_organization_in_current_transaction(organization, using=using)
        episode.refresh_from_db()
        if episode.effect_receipt_id is None:
            episode.effect_receipt = CapabilityInvocationReceipt.objects.using(using).get(
                receipt_id=outcome.receipt.receipt_id
            )
            episode.status = ApprovalEpisode.Status.COMPLETED
            episode.save(update_fields=["effect_receipt", "status", "updated_at"])
    return episode


def expire_lapsed_approval_episode(*, context: CallContext, approval_id: str) -> bool:
    """Commit PENDING -> EXPIRED for the caller's own undecided, lapsed review.

    Runs in its own atomic so the transition survives the ``approval_expired``
    refusal that follows it. A caller already inside an outer atomic (the
    capability door's dispatcher atomic) loses this write when the refusal
    unwinds that atomic, so the HTTP boundary calls this again once the door
    has closed. Idempotent: returns False when there is nothing to expire.
    """

    organization, _actor = _actor_for_context(context)
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        bind_organization_in_current_transaction(organization, using=using)
        episode = (
            ApprovalEpisode.objects.using(using)
            .select_for_update()
            .filter(
                organization=organization,
                id=approval_id,
                principal_subject=context.principal.subject,
                status=ApprovalEpisode.Status.PENDING,
                decision_idempotency_key="",
                expires_at__lte=timezone.now(),
            )
            .first()
        )
        if episode is None:
            return False
        episode.status = ApprovalEpisode.Status.EXPIRED
        episode.version += 1
        episode.save(using=using, update_fields=["status", "version", "updated_at"])
    return True


def defer_approval_episode(*, context: CallContext, approval_id: str) -> ApprovalEpisode:
    """Record "Not now" on one pending episode for its proposing user.

    ``deferred_at`` is non-governed: no version bump, no decision, no run. Only
    a pending episode of the calling principal can be deferred; a repeat keeps
    the first ``deferred_at``. Anything else is refused with the same reason
    codes a decision would get.
    """

    organization, _actor = _actor_for_context(context)
    normalized_id = str(approval_id or "").strip()
    if not normalized_id:
        raise ValueError("approval_id is required")
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        # First statement of this owned atomic: bind before the locked read and
        # the save (whose immutable-check read is an org-scoped statement too).
        bind_organization_in_current_transaction(organization, using=using)
        episode = (
            ApprovalEpisode.objects.using(using)
            .select_for_update()
            .filter(
                organization=organization,
                id=normalized_id,
                principal_subject=context.principal.subject,
                status=ApprovalEpisode.Status.PENDING,
            )
            .first()
        )
        if episode is None:
            current = (
                ApprovalEpisode.objects.using(using)
                .filter(organization=organization, id=normalized_id)
                .only("status", "principal_subject")
                .first()
            )
            if current is None:
                raise AgenticPolicyDenied("approval not found", reason_code="approval_not_found")
            if current.principal_subject != context.principal.subject:
                raise AgenticPolicyDenied(
                    "approval principal mismatch",
                    reason_code="approval_principal_mismatch",
                )
            raise AgenticPolicyDenied(
                "approval is not pending",
                reason_code=f"approval_{current.status}",
            )
        if episode.deferred_at is None:
            episode.deferred_at = timezone.now()
            episode.save(using=using, update_fields=["deferred_at", "updated_at"])
        return episode


def serialize_mandate_version(version: PilotMandateVersion) -> dict[str, Any]:
    mandate = version.mandate
    used = version.budget_reservations.filter(
        status__in=[
            PilotMandateBudgetReservation.Status.RESERVED,
            PilotMandateBudgetReservation.Status.COMMITTED,
        ]
    ).aggregate(time=Sum("time_units"), cost=Sum("cost_units"), effect=Sum("effect_units"))
    return {
        "id": str(mandate.id),
        "version": version.version,
        "status": mandate.status,
        "terminal_reason": mandate.terminal_reason,
        "objective": version.objective,
        "allowed_actions": list(version.allowed_actions),
        "risk_ceiling": version.risk_ceiling,
        "expires_at": version.expires_at.isoformat(),
        "budgets": {
            "time": {
                "limit": version.time_budget_seconds,
                "used": int(used["time"] or 0),
            },
            "cost": {
                "limit": version.cost_budget_microunits,
                "used": int(used["cost"] or 0),
            },
            "effect": {
                "limit": version.effect_budget,
                "used": int(used["effect"] or 0),
            },
        },
    }


def _persisted_rejection_reason_code(episode: ApprovalEpisode) -> str:
    """The normalized code the resolution recorded; blank for anything else.

    Reads only a REJECTED episode's resolution metadata, so an approval can
    never present a rejection taxonomy and an uncoded rejection stays exactly
    the record it always was.
    """

    if episode.decision != "reject":
        return ""
    metadata = getattr(getattr(episode, "resolution_run", None), "metadata", None)
    if not isinstance(metadata, Mapping):
        return ""
    code = str(metadata.get("rejection_reason_code") or "").strip().lower()
    return code if code in PILOT_REJECTION_REASON_CODES else ""


def serialize_approval_episode(episode: ApprovalEpisode) -> dict[str, Any]:
    payload = {
        "id": str(episode.id),
        "version": episode.version,
        "status": episode.status,
        "decision": episode.decision,
        "summary": dict(episode.safe_summary or {}),
        "proposal_run_id": str(episode.proposal_run_id),
        "resolution_run_id": str(episode.resolution_run_id or ""),
        "effect_receipt_id": str(
            getattr(episode.effect_receipt, "receipt_id", "") or ""
        ),
        "expires_at": episode.expires_at.isoformat(),
        "deferred": episode.deferred_at is not None,
        "deferred_at": episode.deferred_at.isoformat() if episode.deferred_at else "",
        "replaces_approval_id": str(
            (episode.safe_summary or {}).get("replaces_approval_id") or ""
        ),
    }
    rejection_reason_code = _persisted_rejection_reason_code(episode)
    if rejection_reason_code:
        payload["rejection_reason_code"] = rejection_reason_code
    return payload


def pending_capability_request(
    *,
    organization: Any,
    approval_id: Any,
    action_key: str,
) -> dict[str, Any] | None:
    """Return a defensive copy of one pending episode's immutable capability request.

    The control-plane boundary for module surfaces that need the request behind
    a pending approval (for example the platform's terminal review question).
    The read is organization-scoped, filtered to the exact ``action_key`` and
    ``ApprovalEpisode.Status.PENDING``, and strictly read-only on the current
    tenant alias: no model instance, no ``safe_summary`` access, no save,
    update, refresh, or lock. ``None`` means the episode is absent, belongs to
    another action, or is no longer pending — the caller renders no request.
    """

    normalized_approval_id = str(approval_id or "").strip()
    normalized_action_key = str(action_key or "").strip()
    if not normalized_approval_id or not normalized_action_key:
        return None
    if not str(getattr(organization, "pk", None) or organization or "").strip():
        # RULING 1: an absent organization must never read as "no pending
        # request". This read opens no transaction, so unbound it returns
        # ``None`` and the caller renders no request -- silently dropping the
        # review question's exact request. Refuse instead.
        raise ValueError(
            "pending_capability_request requires a non-empty organization"
        )
    episode = (
        ApprovalEpisode.objects.using(current_tenant_db_alias())
        .filter(
            organization=organization,
            id=normalized_approval_id,
            action_key=normalized_action_key,
            status=ApprovalEpisode.Status.PENDING,
        )
        .only("capability_request")
        .first()
    )
    if episode is None or not isinstance(episode.capability_request, Mapping):
        return None
    return dict(episode.capability_request)


def approval_episode_readback(
    *, context: CallContext, approval_id: str
) -> dict[str, Any]:
    """Read one tenant-scoped approval through the control-plane boundary."""

    organization, _actor = _actor_for_context(context)
    episode = (
        ApprovalEpisode.objects.using(current_tenant_db_alias())
        .select_related("proposal_run", "resolution_run", "effect_receipt")
        .filter(organization=organization, id=approval_id)
        .first()
    )
    if episode is None:
        raise AgenticPolicyDenied("approval not found", reason_code="approval_not_found")
    if episode.principal_subject != context.principal.subject:
        raise AgenticPolicyDenied(
            "approval principal mismatch",
            reason_code="approval_principal_mismatch",
        )
    return serialize_approval_episode(episode)


def _approval_request_operation(episode: ApprovalEpisode) -> str:
    request = episode.capability_request
    if not isinstance(request, Mapping):
        return ""
    return str(request.get("operation") or "").strip().casefold()


def completed_approval_effect_readback(
    *,
    context: CallContext,
    approval_id: str,
    action_key: str | None = None,
    operation: str | None = None,
) -> dict[str, Any] | None:
    """Return one completed effect through the control-plane ownership boundary.

    ``action_key`` and ``operation`` are optional filters. A filter that is
    ``None`` or blank is skipped; a given filter must match exactly. The
    episode must be COMPLETED, belong to the calling principal, and carry a
    SUCCEEDED effect receipt. A PENDING receipt (an async effect that has not
    run yet) returns ``None``.
    """

    organization, _actor = _actor_for_context(context)
    normalized_approval_id = str(approval_id or "").strip()
    normalized_action_key = str(action_key or "").strip()
    normalized_operation = str(operation or "").strip().casefold()
    if not normalized_approval_id:
        return None

    filters: dict[str, Any] = {
        "organization": organization,
        "id": normalized_approval_id,
        "principal_subject": context.principal.subject,
        "status": ApprovalEpisode.Status.COMPLETED,
    }
    if normalized_action_key:
        filters["action_key"] = normalized_action_key

    using = current_tenant_db_alias()
    episode = (
        ApprovalEpisode.objects.using(using)
        .select_related("effect_receipt")
        .filter(**filters)
        .first()
    )
    if episode is None or episode.effect_receipt is None:
        return None
    episode_operation = _approval_request_operation(episode)
    if normalized_operation and episode_operation != normalized_operation:
        return None

    receipt = episode.effect_receipt
    if receipt.status != CapabilityInvocationReceipt.Status.SUCCEEDED:
        return None
    receipt_payload = (
        dict(receipt.receipt_payload)
        if isinstance(receipt.receipt_payload, Mapping)
        else {}
    )
    result_preview = receipt_payload.get("result_preview")
    result_preview = (
        dict(result_preview) if isinstance(result_preview, Mapping) else {}
    )
    return {
        "approval_id": str(episode.id),
        "receipt": {
            "receipt_id": str(receipt.receipt_id),
            "action_key": receipt.action_key,
            "action_version": receipt.action_version,
            "status": receipt.status,
        },
        "result_preview": result_preview,
        "replayed": bool(receipt_payload.get("replayed")),
        "action_key": episode.action_key,
        "operation": episode_operation,
    }


def rejected_approval_readback(*, context: CallContext, approval_id: str) -> dict[str, str] | None:
    """Return one operator rejection through the control-plane ownership boundary.

    The episode must belong to the calling principal, be REJECTED with the
    ``reject`` decision, and have a CANCELLED resolution run with the
    ``operator_rejected`` terminal reason. The result carries identifiers only:
    never the capability request or free text.
    """

    organization, _actor = _actor_for_context(context)
    normalized_approval_id = str(approval_id or "").strip()
    if not normalized_approval_id:
        return None
    episode = (
        ApprovalEpisode.objects.using(current_tenant_db_alias())
        .select_related("resolution_run")
        .filter(
            organization=organization,
            id=normalized_approval_id,
            principal_subject=context.principal.subject,
            status=ApprovalEpisode.Status.REJECTED,
            decision="reject",
            resolution_run__isnull=False,
            resolution_run__status=EngineRun.Status.CANCELLED,
            resolution_run__terminal_reason="operator_rejected",
        )
        .first()
    )
    if episode is None or episode.resolution_run_id is None:
        return None
    return {
        "approval_id": str(episode.id),
        "action_key": episode.action_key,
        "operation": _approval_request_operation(episode),
        "resolution_run_id": str(episode.resolution_run_id),
    }


class PilotMandateReadHandler:
    def invoke(self, context: Any, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        call_context = CallContext(
            org_id=context.organization.id,
            principal=UserPrincipal(subject=str(context.actor.id)),
        )
        _actor_for_context(call_context)
        rows = PilotMandateVersion.objects.select_related("mandate").filter(
            organization=context.organization,
            mandate__principal_subject=str(context.actor.id),
            mandate__current_version=F("version"),
        )
        mandate_id = str(payload.get("mandate_id") or "").strip()
        if mandate_id:
            rows = rows.filter(mandate_id=mandate_id)
        limit = max(1, min(int(payload.get("limit", 25)), 100))
        return {"mandates": [serialize_mandate_version(row) for row in rows[:limit]]}
class PilotMandateWriteHandler:
    def invoke(self, context: Any, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        call_context = CallContext(
            org_id=context.organization.id,
            principal=UserPrincipal(subject=str(context.actor.id)),
        )
        operation = str(payload.get("operation") or "").strip()
        if operation == "create":
            version = create_pilot_mandate(context=call_context, request=payload)
            return {"operation": operation, "mandate": serialize_mandate_version(version)}
        mandate_id = str(payload.get("mandate_id") or "").strip()
        if not mandate_id:
            raise ValueError("mandate_id is required")
        if operation == "version":
            version = version_pilot_mandate(
                context=call_context,
                mandate_id=mandate_id,
                request=payload,
            )
            return {"operation": operation, "mandate": serialize_mandate_version(version)}
        if operation == "evaluate_objective":
            evaluation = evaluate_pilot_mandate_objective(
                context=call_context,
                mandate_id=mandate_id,
                mandate_version=payload.get("mandate_version"),
                criteria=payload.get("success_criteria"),
                observations=payload.get("observations"),
            )
            return {
                "operation": operation,
                "mandate": serialize_mandate_version(evaluation.version),
                "objective_met": evaluation.met,
            }
        if operation in {"stop", "revoke"}:
            mandate = terminate_pilot_mandate(
                context=call_context,
                mandate_id=mandate_id,
                operation=operation,
                reason=str(payload.get("reason") or ""),
                expected_version=(
                    int(payload["mandate_version"])
                    if payload.get("mandate_version") is not None
                    else None
                ),
            )
            version = mandate.versions.get(version=mandate.current_version)
            return {"operation": operation, "mandate": serialize_mandate_version(version)}
        raise ValueError("unsupported pilot mandate operation")


class EpisodicApprovalReadHandler:
    def invoke(self, context: Any, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        call_context = CallContext(
            org_id=context.organization.id,
            principal=UserPrincipal(subject=str(context.actor.id)),
        )
        _actor_for_context(call_context)
        rows = ApprovalEpisode.objects.select_related(
            "proposal_run", "resolution_run", "effect_receipt"
        ).filter(
            organization=context.organization,
            principal_subject=str(context.actor.id),
        )
        approval_id = str(payload.get("approval_id") or "").strip()
        if approval_id:
            rows = rows.filter(id=approval_id)
        status = str(payload.get("status") or "").strip()
        if status:
            rows = rows.filter(status=status)
            if status == ApprovalEpisode.Status.PENDING:
                # A lapsed review is no longer decidable; the read stays
                # write-free and the refused decision records the lapse.
                rows = rows.filter(expires_at__gt=timezone.now())
        limit = max(1, min(int(payload.get("limit", 25)), 100))
        return {"approvals": [serialize_approval_episode(row) for row in rows[:limit]]}


def _serialize_approval_episode_bound(organization: Any, episode: ApprovalEpisode) -> dict[str, Any]:
    """Serialize under a tenant bind: the effect receipt is a lazy org-scoped read.

    The write handler runs segmented (no door atomic) and requests run in
    autocommit, so once resolve's own atomic commits no bind survives; an
    unbound read under forced RLS returns no row and the id would read "".
    """

    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        bind_organization_in_current_transaction(organization, using=using)
        return serialize_approval_episode(episode)


class EpisodicApprovalWriteHandler:
    # resolve_approval_episode holds its own short transactions and records its
    # own failure (FAILED / approved_effect_failed) before re-raising; one outer
    # dispatcher transaction would roll that record and the decision back, leave
    # the review pending and let a second decision run the effect again.
    segmented_capability_transactions = True

    def invoke(self, context: Any, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        call_context = CallContext(
            org_id=context.organization.id,
            principal=UserPrincipal(subject=str(context.actor.id)),
        )
        # An omitted operation means decide: the Aria decide door
        # (``ai_agents.views``) sends the five decision fields and no operation.
        operation = str(payload.get("operation") or "decide").strip().lower()
        if operation == "defer":
            episode = defer_approval_episode(
                context=call_context,
                approval_id=str(payload.get("approval_id") or ""),
            )
            return {
                "operation": "defer",
                "approval": _serialize_approval_episode_bound(context.organization, episode),
            }
        if operation != "decide":
            raise ValueError("operation must be decide or defer")
        for field in ("decision", "decision_idempotency_key", "expected_version"):
            if payload.get(field) in {None, ""}:
                raise ValueError(f"{field} is required")
        try:
            expected_version = int(payload.get("expected_version"))
        except (TypeError, ValueError) as exc:
            raise ValueError("expected_version must be an integer") from exc
        episode = resolve_approval_episode(
            context=call_context,
            approval_id=str(payload.get("approval_id") or ""),
            decision=str(payload.get("decision") or ""),
            expected_version=expected_version,
            idempotency_key=str(payload.get("decision_idempotency_key") or ""),
            reason=str(payload.get("reason") or ""),
            rejection_reason_code=payload.get("rejection_reason_code"),
        )
        return {
            "operation": "decide",
            "approval": _serialize_approval_episode_bound(context.organization, episode),
        }


def register_agentic_policy_capabilities() -> None:
    from .capabilities import register_capability_handler

    register_capability_handler(
        "command_center_control_plane",
        "pilot_mandate_governance",
        "read",
        PilotMandateReadHandler(),
        persistent=True,
    )
    register_capability_handler(
        "command_center_control_plane",
        "pilot_mandate_governance",
        "write",
        PilotMandateWriteHandler(),
        persistent=True,
    )
    register_capability_handler(
        "command_center_control_plane",
        "episodic_approval",
        "read",
        EpisodicApprovalReadHandler(),
        persistent=True,
    )
    register_capability_handler(
        "command_center_control_plane",
        "episodic_approval",
        "write",
        EpisodicApprovalWriteHandler(),
        persistent=True,
    )
