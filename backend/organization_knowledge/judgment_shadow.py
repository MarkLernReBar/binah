"""Shadow evidence for Jev judgments: what it answered, beside what decided.

ADR 0004 (``docs/adr/0004-one-jev-transport-shadow-first.md``) settles the
order of operations for Researcher v1: the existing logic decides, Jev records
its answer beside it, and Jev may gate nothing until agreement with the
shadowed decision has been measured. This module is that record and that
measurement. It never returns a decision to a caller and no caller may use it
to choose a branch: :func:`record_shadow_decision` returns ``None`` and the
only readers are :func:`shadow_decisions` and :func:`agreement_report`.

Storage is deliberately not a new table. The repository already keeps Jev
evidence as an append-only :class:`organization_knowledge.models.KnowledgeAccessReceipt`
with a ``metadata["judge"]`` block (``organization_knowledge.judgment_rerank``
produces that block and ``organization_knowledge.judgment_health`` aggregates
it), and that receipt is the audit substrate every governed judgment already
writes to. A second, nearly identical decision table would need a second
migration, a second RLS declaration and a second retention story to hold the
same four facts. The operation name keeps the two populations separable:
``judgment_health.judge_report`` only aggregates its own operations, so a
research shadow row is not counted as a knowledge read.

One row is one question and one answer:

* ``question`` -- the instruction Jev was asked, truncated to
  :data:`MAX_QUESTION_CHARS` so one pasted document cannot become the row.
* ``probability`` -- the probability that produced ``branch``. For a ``noul``
  question that is the noul probability; for a ``choice`` it is the summed
  mass of the branch's options, never the per-option distribution.
* ``branch`` -- the branch Jev named, in the caller's own vocabulary.
* ``model_version`` -- the model the transport actually answered with
  (``JudgmentResponse.model``), not the pin the caller hoped for. They can
  differ on a provider-side rollout and that difference is evidence.
* ``shadowed_branch`` and ``agreed`` -- what the existing logic chose, and
  whether the two match. An empty branch is a real answer ("unresolved"), so a
  synonym gap (Jev names a field the rule could not) and a joint abstention are
  both compared. ``agreed`` is ``None`` only when the judgment was skipped:
  nothing answered, so there is no comparison to make.

The write is best effort in exactly one direction: a shadow row must never
fail the stage that produced it, so a database fault is logged at ERROR with
the judgment and organization and the caller continues. It is never silent --
an unrecorded judgment is the defect this module exists to expose.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from django.utils import timezone

logger = logging.getLogger("okl.jev.shadow")

SCHEMA_VERSION = "research_jev_shadow.v1"

#: The receipt operation every shadow row carries. Kept distinct from knowledge
#: read operations so the knowledge judge report never counts a research row.
OPERATION = "research_jev_shadow"
PURPOSE = "research_jev_shadow"
ACTOR_ID = "system:research_jev_shadow"

#: The two judgments Researcher v1 shadows (spec §9).
JUDGMENT_CANVAS_COLUMN = "research_canvas_column"
JUDGMENT_CLAIM_ADJUDICATION = "research_claim_adjudication"

STATUS_ANSWERED = "answered"
STATUS_SKIPPED = "skipped"

#: Below this many compared rows the report prints counts and refuses a rate.
MIN_SAMPLE = 30

MAX_QUESTION_CHARS = 2_000
MAX_BRANCH_CHARS = 120
MAX_MODEL_VERSION_CHARS = 80
DEFAULT_LIMIT = 5_000

#: The receipt schema requires at least one permission. This row is written by
#: the system, so the scope names the read authority the evidence belongs to
#: rather than impersonating a human permission set.
RECEIPT_PERMISSION_SCOPE = ("organization_knowledge:read",)


class ShadowLogError(ValueError):
    """A stored row does not carry the shadow contract this module reads."""


@dataclass(frozen=True)
class ShadowDecision:
    """One Jev answer, read back out of its receipt."""

    receipt_id: str
    organization_id: str
    judgment_name: str
    question: str
    question_id: str
    probability: float
    branch: str
    shadowed_branch: str
    agreed: bool | None
    model_version: str
    probabilities: Mapping[str, float]
    status: str
    skip_reason: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: float
    occurred_at: datetime


@dataclass(frozen=True)
class BranchCounts:
    """One branch's agreement counts within one judgment."""

    branch: str
    shadowed: int = 0
    agreed: int = 0

    @property
    def agreement_rate(self) -> float | None:
        return round(self.agreed / self.shadowed, 4) if self.shadowed else None


@dataclass(frozen=True)
class AgreementReport:
    """How often Jev agreed with the decision that actually ran.

    ``sample_sufficient`` is the only thing that may justify gating later: a
    rate under :data:`MIN_SAMPLE` compared rows is presented with its counts
    and explicitly refused as evidence. It is not a score to optimise.
    """

    judgment_name: str
    organization_id: str | None
    total: int = 0
    answered: int = 0
    skipped: int = 0
    shadowed: int = 0
    agreed: int = 0
    agreement_rate: float | None = None
    sample_sufficient: bool = False
    min_sample: int = MIN_SAMPLE
    branches: tuple[BranchCounts, ...] = ()
    model_versions: Mapping[str, int] = field(default_factory=dict)
    skip_reasons: Mapping[str, int] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def as_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "judgment_name": self.judgment_name,
            "organization_id": self.organization_id,
            "total": self.total,
            "answered": self.answered,
            "skipped": self.skipped,
            "shadowed": self.shadowed,
            "agreed": self.agreed,
            "agreement_rate": self.agreement_rate,
            "sample_sufficient": self.sample_sufficient,
            "min_sample": self.min_sample,
            "branches": {
                row.branch: {
                    "shadowed": row.shadowed,
                    "agreed": row.agreed,
                    "agreement_rate": row.agreement_rate,
                }
                for row in self.branches
            },
            "model_versions": dict(self.model_versions),
            "skip_reasons": dict(self.skip_reasons),
        }


def _bounded(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _probability(value: Any) -> float:
    try:
        return min(1.0, max(0.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _cost(value: Any) -> Decimal:
    """Six places, exactly the receipt column's precision; never Decimal(float)."""

    try:
        return Decimal(str(value or 0)).quantize(Decimal("0.000001"))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)


def _probabilities(value: Any) -> dict[str, float]:
    if not isinstance(value, Mapping):
        return {}
    bounded: dict[str, float] = {}
    for key, probability in value.items():
        name = _bounded(key, MAX_BRANCH_CHARS)
        if name:
            bounded[name] = _probability(probability)
    return bounded


def record_shadow_decision(
    *,
    organization: Any,
    judgment_name: str,
    question: str,
    branch: str,
    probability: float = 0.0,
    model_version: str = "",
    shadowed_branch: str = "",
    probabilities: Mapping[str, float] | None = None,
    question_id: str = "",
    status: str = STATUS_ANSWERED,
    skip_reason: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: float = 0.0,
    latency_ms: float = 0.0,
) -> None:
    """Append one shadow row. Never raises; a fault is logged at ERROR."""

    from tenancy.connection_manager import current_tenant_db_alias
    from tenancy.rls import tenant_database_unit_if_unbound

    from organization_knowledge.models import KnowledgeAccessReceipt

    try:
        organization_id = getattr(organization, "id", organization)
        chosen = _bounded(branch, MAX_BRANCH_CHARS)
        compared = _bounded(shadowed_branch, MAX_BRANCH_CHARS)
        answered = STATUS_ANSWERED if status != STATUS_SKIPPED else STATUS_SKIPPED
        # An EMPTY branch is a real branch here: the canvas's deterministic
        # rule and Jev both say "unresolved", and a synonym gap is Jev naming a
        # field the rule could not. Agreement is therefore compared whenever
        # the judgment answered, even when one or both branches are "". Only a
        # skipped judgment (nothing answered) has no comparison -- treating ""
        # as "no answer" silently dropped exactly the disagreements the shadow
        # exists to measure.
        judge = {
            "schema_version": SCHEMA_VERSION,
            "judgment_name": _bounded(judgment_name, MAX_BRANCH_CHARS),
            "question": _bounded(question, MAX_QUESTION_CHARS),
            "question_id": _bounded(question_id, MAX_BRANCH_CHARS),
            "probability": _probability(probability),
            "branch": chosen,
            "shadowed_branch": compared,
            "agreed": None if answered == STATUS_SKIPPED else chosen == compared,
            "model_version": _bounded(model_version, MAX_MODEL_VERSION_CHARS),
            "probabilities": _probabilities(probabilities),
            "status": answered,
            "skip_reason": _bounded(skip_reason, MAX_BRANCH_CHARS),
            "input_tokens": max(0, int(input_tokens or 0)),
            "output_tokens": max(0, int(output_tokens or 0)),
            "cost_usd": max(0.0, float(cost_usd or 0.0)),
            "latency_ms": max(0.0, float(latency_ms or 0.0)),
            "occurred_at": timezone.now().isoformat(),
        }
        with tenant_database_unit_if_unbound(
            organization_id,
            using=current_tenant_db_alias(),
        ):
            KnowledgeAccessReceipt.objects.create(
                organization_id=organization_id,
                request_id=f"jev-shadow:{uuid.uuid4()}",
                actor_id=ACTOR_ID,
                permission_scope=list(RECEIPT_PERMISSION_SCOPE),
                purpose=PURPOSE,
                operation=OPERATION,
                status=KnowledgeAccessReceipt.Status.SUCCEEDED,
                object_count=1,
                latency_ms=max(0, round(float(latency_ms or 0.0))),
                token_count=max(0, int(input_tokens or 0) + int(output_tokens or 0)),
                cost_usd=_cost(cost_usd),
                metadata={"judge": judge},
            )
    except Exception:  # a shadow row must never fail the stage it observes
        logger.exception(
            "research shadow judgment write failed organization=%s judgment=%s",
            getattr(organization, "id", organization),
            judgment_name,
        )


def _decision_from_row(row: Any) -> ShadowDecision | None:
    metadata = row.metadata if isinstance(row.metadata, Mapping) else {}
    judge = metadata.get("judge")
    if not isinstance(judge, Mapping):
        return None
    if judge.get("schema_version") != SCHEMA_VERSION:
        return None
    judgment_name = _bounded(judge.get("judgment_name"), MAX_BRANCH_CHARS)
    if not judgment_name:
        raise ShadowLogError(f"shadow receipt {row.id} carries no judgment name")
    agreed = judge.get("agreed")
    return ShadowDecision(
        receipt_id=str(row.id),
        organization_id=str(row.organization_id),
        judgment_name=judgment_name,
        question=str(judge.get("question") or ""),
        question_id=str(judge.get("question_id") or ""),
        probability=_probability(judge.get("probability")),
        branch=str(judge.get("branch") or ""),
        shadowed_branch=str(judge.get("shadowed_branch") or ""),
        agreed=agreed if isinstance(agreed, bool) else None,
        model_version=str(judge.get("model_version") or ""),
        probabilities=_probabilities(judge.get("probabilities")),
        status=str(judge.get("status") or STATUS_ANSWERED),
        skip_reason=str(judge.get("skip_reason") or ""),
        input_tokens=int(judge.get("input_tokens") or 0),
        output_tokens=int(judge.get("output_tokens") or 0),
        cost_usd=float(judge.get("cost_usd") or 0.0),
        latency_ms=float(judge.get("latency_ms") or row.latency_ms or 0.0),
        occurred_at=row.created_at,
    )


def shadow_decisions(
    *,
    organization: Any | None = None,
    judgment_name: str = "",
    limit: int = DEFAULT_LIMIT,
) -> list[ShadowDecision]:
    """Read the shadow rows back, newest first, optionally for one judgment."""

    from tenancy.connection_manager import current_tenant_db_alias
    from tenancy.rls import tenant_database_unit_if_unbound

    from organization_knowledge.models import KnowledgeAccessReceipt

    rows: list[Any] = []
    alias = current_tenant_db_alias()
    bounded_limit = max(1, min(int(limit), DEFAULT_LIMIT))
    if organization is not None:
        organization_id = getattr(organization, "id", organization)
        with tenant_database_unit_if_unbound(organization_id, using=alias):
            rows = list(
                KnowledgeAccessReceipt.objects.filter(
                    organization_id=organization_id,
                    operation=OPERATION,
                ).order_by("-created_at")[:bounded_limit]
            )
    else:
        rows = list(
            KnowledgeAccessReceipt.objects.filter(operation=OPERATION).order_by(
                "-created_at"
            )[:bounded_limit]
        )
    wanted = _bounded(judgment_name, MAX_BRANCH_CHARS)
    decisions: list[ShadowDecision] = []
    for row in rows:
        decision = _decision_from_row(row)
        if decision is None:
            continue
        if wanted and decision.judgment_name != wanted:
            continue
        decisions.append(decision)
    return decisions


def agreement_report(
    *,
    organization: Any | None = None,
    judgment_name: str,
    limit: int = DEFAULT_LIMIT,
) -> AgreementReport:
    """Count how often Jev's branch matched the branch that actually ran."""

    decisions = shadow_decisions(
        organization=organization,
        judgment_name=judgment_name,
        limit=limit,
    )
    answered = 0
    skipped = 0
    branches: dict[str, BranchCounts] = {}
    model_versions: dict[str, int] = {}
    skip_reasons: dict[str, int] = {}
    shadowed = 0
    agreed = 0
    for decision in decisions:
        if decision.status == STATUS_SKIPPED:
            skipped += 1
            reason = decision.skip_reason or "unavailable"
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
            continue
        answered += 1
        if decision.model_version:
            model_versions[decision.model_version] = (
                model_versions.get(decision.model_version, 0) + 1
            )
        if decision.agreed is None:
            continue
        shadowed += 1
        counts = branches.get(decision.branch) or BranchCounts(branch=decision.branch)
        branches[decision.branch] = BranchCounts(
            branch=decision.branch,
            shadowed=counts.shadowed + 1,
            agreed=counts.agreed + (1 if decision.agreed else 0),
        )
        if decision.agreed:
            agreed += 1
    return AgreementReport(
        judgment_name=_bounded(judgment_name, MAX_BRANCH_CHARS),
        organization_id=(
            None if organization is None else str(getattr(organization, "id", organization))
        ),
        total=len(decisions),
        answered=answered,
        skipped=skipped,
        shadowed=shadowed,
        agreed=agreed,
        agreement_rate=round(agreed / shadowed, 4) if shadowed else None,
        sample_sufficient=shadowed >= MIN_SAMPLE,
        branches=tuple(branches[key] for key in sorted(branches)),
        model_versions=model_versions,
        skip_reasons=skip_reasons,
    )


__all__ = [
    "JUDGMENT_CANVAS_COLUMN",
    "JUDGMENT_CLAIM_ADJUDICATION",
    "MIN_SAMPLE",
    "OPERATION",
    "SCHEMA_VERSION",
    "STATUS_ANSWERED",
    "STATUS_SKIPPED",
    "AgreementReport",
    "BranchCounts",
    "ShadowDecision",
    "ShadowLogError",
    "agreement_report",
    "record_shadow_decision",
    "shadow_decisions",
]
