"""Read-only calibration report for the knowledge review triage labels (PRD Slice 3).

One question: when triage labelled a candidate ``supported``, ``ambiguous`` or
``unsupported``, what did the human reviewer decide? For every decided
candidate the report takes the latest triage annotation that existed strictly
before the decision time (an annotation appended after the decision never
counts) and compares its label with the decision outcome.

What counts as a human decision here mirrors ``_pending_candidate_queryset``
(``backend/organization_knowledge/views.py:210``):

* ``accepted`` -- an ``AcceptedKnowledgeRevision`` row names the candidate
  (``backend/organization_knowledge/models.py:721``), written by
  ``publish_accepted`` (``backend/organization_knowledge/lifecycle.py:472``).
* ``rejected`` -- a succeeded ``reject_candidate`` receipt carries
  ``metadata.candidate_id`` (``backend/organization_knowledge/lifecycle.py:1248```,
  paired the same way at ``backend/organization_knowledge/views.py:216``).
* ``superseded`` -- the candidate was accepted, but a later accepted revision
  supersedes its revision through
  ``AcceptedKnowledgeRevision.supersedes_revision_id``
  (``backend/organization_knowledge/models.py:758``); the review screen shows
  such a revision as ``superseded`` (``backend/organization_knowledge/views.py:1131``).
  A superseded candidate folds to **rejected** for this report: the human later
  replaced the claim text the triage had scored, so the effective decision on
  that text is negative. A retraction is not folded; a candidate accepted and
  later retracted still counts as accepted here.

Agreement per label: ``supported`` predicts acceptance and ``unsupported``
predicts rejection, so their agreement rate is the matching decision share.
``ambiguous`` predicts no decision, so it has no agreement rate; its
accept/reject split is the finding. Rates are presented only at or above
``MIN_SAMPLE`` decided candidates per label; below that the report prints
"too few to conclude" and presents counts only.

The support-score checks read ``detail["support_score"]``
(``backend/organization_knowledge/judgment_triage.py:231``) and review the two
``_route_support`` cut points (``backend/organization_knowledge/judgment_triage.py:173``):
0.5 and 1.5 on the 0-2 score. Each cut is read as a hard accept/reject
threshold (score at or above the cut predicts acceptance) and reported at the
cut and at plus or minus 0.1, with the counts on each side.

This module only reads. It writes no row, records no receipt, and changes no
cut point, label, candidate or annotation: the merged report command
``knowledge_judgment_report`` records no receipt for its reads either
(``backend/organization_knowledge/management/commands/knowledge_judgment_report.py``),
and this report follows that convention.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Iterator, Mapping
from uuid import UUID

from django.utils import timezone

from .judgment_triage import AMBIGUOUS, SUPPORTED, UNSUPPORTED
from .models import (
    AcceptedKnowledgeRevision,
    KnowledgeAccessReceipt,
    KnowledgeCandidate,
    KnowledgeTriageAnnotation,
)

SCHEMA_VERSION = "knowledge_judgment_calibration.v1"
MIN_SAMPLE = 30
DEFAULT_LIMIT = 500

#: Cut points of ``_route_support`` (judgment_triage.py:173).
CUT_POINTS = (0.5, 1.5)
CUT_STEP = 0.1

REJECT_OPERATION = "reject_candidate"

LABELS = (SUPPORTED, AMBIGUOUS, UNSUPPORTED)
DECISION_ACCEPTED = "accepted"
DECISION_REJECTED = "rejected"
DECISION_SUPERSEDED = "superseded"
OUTCOMES = (DECISION_ACCEPTED, DECISION_REJECTED)
SCORE_BUCKETS = ("0.00-0.50", "0.50-1.00", "1.00-1.50", "1.50-2.00")
BUCKET_WIDTH = 0.5


class CalibrationDataError(ValueError):
    """Stored rows carry data this report cannot read honestly."""


@dataclass
class SideCounts:
    n: int = 0
    accepted: int = 0
    rejected: int = 0

    def add(self, outcome: str) -> None:
        self.n += 1
        if outcome == DECISION_ACCEPTED:
            self.accepted += 1
        else:
            self.rejected += 1


@dataclass
class CutPosition:
    cut: float
    below: SideCounts
    at_or_above: SideCounts
    agreement_rate: float | None
    sample_sufficient: bool
    note: str


@dataclass
class CutPointCheck:
    cut: float
    positions: list[CutPosition]


@dataclass
class LabelSummary:
    label: str
    n: int
    accepted: int
    rejected: int
    agreement_rate: float | None
    agreement_basis: str
    sample_sufficient: bool
    note: str


@dataclass
class ScoreSummary:
    n: int
    minimum: float | None
    maximum: float | None
    mean: float | None
    buckets: dict[str, int]


@dataclass
class OrganizationCalibration:
    organization_id: str
    decided: int
    sampled: int
    excluded_by_limit: int
    without_pre_decision_annotation: int
    conflicting_decisions: int
    annotations_without_support_score: int
    decisions: dict[str, int]
    labels: dict[str, LabelSummary]
    score_distribution: dict[str, ScoreSummary]
    cut_points: dict[str, CutPointCheck]


@dataclass
class CalibrationReport:
    schema_version: str
    generated_at: str
    mode: str
    limit: int
    min_sample: int
    read_only: bool
    organizations_without_decisions: int
    organizations: list[OrganizationCalibration] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DecisionRecord:
    candidate_id: str
    decided_at: datetime
    decision: str
    outcome: str


@contextmanager
def _tenant_bound(organization_id: str) -> Iterator[None]:
    """Bind the tenant context for the read, the way ``judge_report`` does."""

    from tenancy.context import get_current_organization_id, set_current_organization_id

    previous_bind = get_current_organization_id()
    set_current_organization_id(organization_id)
    try:
        yield
    finally:
        set_current_organization_id(previous_bind)


def _strict_uuid(value: str, *, source: str) -> str:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError) as exc:
        raise CalibrationDataError(f"{source} carries a non-UUID id {value!r}") from exc


def _decision_records(
    organization_id: str,
) -> tuple[dict[str, DecisionRecord], dict[str, int]]:
    """Human decisions for one organization, keyed by candidate id.

    A candidate with both an acceptance and a rejection is contradictory, so it
    is counted in ``conflicting_decisions`` and left out of the comparison.
    """

    accepted: dict[str, AcceptedKnowledgeRevision] = {}
    for revision in (
        AcceptedKnowledgeRevision.objects.filter(organization_id=organization_id)
        .order_by("candidate_id", "created_at", "id")
        .iterator(chunk_size=500)
    ):
        accepted[str(revision.candidate_id)] = revision
    superseded_revision_ids: set[str] = set()
    if accepted:
        superseded_revision_ids = {
            str(value)
            for value in AcceptedKnowledgeRevision.objects.filter(
                organization_id=organization_id,
                supersedes_revision_id__in=[revision.id for revision in accepted.values()],
            ).values_list("supersedes_revision_id", flat=True)
        }

    rejected: dict[str, KnowledgeAccessReceipt] = {}
    for receipt in (
        KnowledgeAccessReceipt.objects.filter(
            organization_id=organization_id,
            operation=REJECT_OPERATION,
            status=KnowledgeAccessReceipt.Status.SUCCEEDED,
        )
        .order_by("created_at", "id")
        .iterator(chunk_size=500)
    ):
        candidate_id = str((receipt.metadata or {}).get("candidate_id") or "")
        if not candidate_id:
            continue
        rejected.setdefault(
            _strict_uuid(candidate_id, source=f"reject receipt {receipt.id}"), receipt
        )

    owned_rejects = {
        str(value)
        for value in KnowledgeCandidate.objects.filter(
            organization_id=organization_id, id__in=list(rejected)
        ).values_list("id", flat=True)
    }

    anomalies = {"conflicting_decisions": 0, "rejections_without_candidate": 0}
    records: dict[str, DecisionRecord] = {}
    for candidate_id, revision in accepted.items():
        if candidate_id in rejected:
            anomalies["conflicting_decisions"] += 1
            continue
        is_superseded = str(revision.id) in superseded_revision_ids
        records[candidate_id] = DecisionRecord(
            candidate_id=candidate_id,
            decided_at=revision.created_at,
            decision=DECISION_SUPERSEDED if is_superseded else DECISION_ACCEPTED,
            outcome=DECISION_REJECTED if is_superseded else DECISION_ACCEPTED,
        )
    for candidate_id, receipt in rejected.items():
        if candidate_id in accepted:
            continue
        if candidate_id not in owned_rejects:
            anomalies["rejections_without_candidate"] += 1
            continue
        records[candidate_id] = DecisionRecord(
            candidate_id=candidate_id,
            decided_at=receipt.created_at,
            decision=DECISION_REJECTED,
            outcome=DECISION_REJECTED,
        )
    return records, anomalies


def _latest_annotations_before(
    organization_id: str,
    records: Mapping[str, DecisionRecord],
) -> dict[str, KnowledgeTriageAnnotation]:
    """Latest candidate annotation strictly before each decision time."""

    latest: dict[str, KnowledgeTriageAnnotation] = {}
    if not records:
        return latest
    for annotation in (
        KnowledgeTriageAnnotation.objects.filter(
            organization_id=organization_id,
            subject_kind="candidate",
            candidate_id__in=list(records),
        )
        .order_by("candidate_id", "created_at", "id")
        .iterator(chunk_size=500)
    ):
        candidate_id = str(annotation.candidate_id)
        if annotation.created_at >= records[candidate_id].decided_at:
            continue
        latest[candidate_id] = annotation
    return latest


def _support_score(annotation: KnowledgeTriageAnnotation) -> float | None:
    """The stored support score, or ``None`` when the detail carries none."""

    detail = annotation.detail
    if not isinstance(detail, Mapping):
        return None
    if "support_score" not in detail:
        return None
    raw = detail.get("support_score")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise CalibrationDataError(
            f"triage annotation {annotation.id} carries a non-numeric support_score {raw!r}"
        )
    return float(raw)


def _annotation_label(annotation: KnowledgeTriageAnnotation) -> str:
    if annotation.label not in LABELS:
        raise CalibrationDataError(
            f"triage annotation {annotation.id} carries unknown candidate label "
            f"{annotation.label!r}"
        )
    return annotation.label


def _rate(numerator: int, denominator: int, *, sample: int) -> float | None:
    if sample < MIN_SAMPLE or denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _label_summary(label: str, n: int, accepted: int, rejected: int) -> LabelSummary:
    sufficient = n >= MIN_SAMPLE
    if n == 0:
        return LabelSummary(
            label=label,
            n=0,
            accepted=0,
            rejected=0,
            agreement_rate=None,
            agreement_basis="no decided candidates carry this label",
            sample_sufficient=False,
            note="No decided candidates carry this label.",
        )
    if label == SUPPORTED:
        basis = "accepted share; the label predicts acceptance"
        agreement = accepted
        story = f"Humans accepted {accepted} of the {n} candidates triage called supported."
    elif label == UNSUPPORTED:
        basis = "rejected share; the label predicts rejection"
        agreement = rejected
        story = f"Humans rejected {rejected} of the {n} candidates triage called unsupported."
    else:
        basis = "not defined; the label predicts no decision"
        agreement = None
        story = (
            f"Triage sat on the fence on {n} candidates; humans accepted {accepted} "
            f"and rejected {rejected}. The label predicts no decision, so there is "
            f"no agreement rate."
        )
    if not sufficient:
        basis = "not presented; too few to conclude"
        note = f"Too few to conclude ({n} decided; need {MIN_SAMPLE})."
    else:
        note = story
    return LabelSummary(
        label=label,
        n=n,
        accepted=accepted,
        rejected=rejected,
        agreement_rate=_rate(agreement, n, sample=n) if agreement is not None else None,
        agreement_basis=basis,
        sample_sufficient=sufficient,
        note=note,
    )


def _score_summary(values: list[float]) -> ScoreSummary:
    buckets = {edge: 0 for edge in SCORE_BUCKETS}
    for score in values:
        index = min(int(score / BUCKET_WIDTH), len(SCORE_BUCKETS) - 1)
        buckets[SCORE_BUCKETS[max(index, 0)]] += 1
    if not values:
        return ScoreSummary(n=0, minimum=None, maximum=None, mean=None, buckets=buckets)
    return ScoreSummary(
        n=len(values),
        minimum=round(min(values), 3),
        maximum=round(max(values), 3),
        mean=round(sum(values) / len(values), 3),
        buckets=buckets,
    )


def _cut_position(cut: float, scored: list[tuple[float, str]]) -> CutPosition:
    below = SideCounts()
    at_or_above = SideCounts()
    for score, outcome in scored:
        (below if score < cut else at_or_above).add(outcome)
    agreement = at_or_above.accepted + below.rejected
    n = below.n + at_or_above.n
    sufficient = n >= MIN_SAMPLE
    rate = _rate(agreement, n, sample=n)
    if sufficient:
        note = (
            f"Score at or above the cut predicts acceptance: this threshold would "
            f"have matched the human decision on {agreement} of {n} scored candidates."
        )
    else:
        note = f"Too few to conclude ({n} scored; need {MIN_SAMPLE})."
    return CutPosition(
        cut=round(cut, 1),
        below=below,
        at_or_above=at_or_above,
        agreement_rate=rate,
        sample_sufficient=sufficient,
        note=note,
    )


def _cut_checks(scored: list[tuple[float, str]]) -> dict[str, CutPointCheck]:
    checks: dict[str, CutPointCheck] = {}
    for cut in CUT_POINTS:
        positions = [
            _cut_position(round(cut - CUT_STEP, 1), scored),
            _cut_position(cut, scored),
            _cut_position(round(cut + CUT_STEP, 1), scored),
        ]
        checks[f"{cut:g}"] = CutPointCheck(cut=cut, positions=positions)
    return checks


def calibration_for_organization(
    *, organization_id: str, limit: int = DEFAULT_LIMIT
) -> OrganizationCalibration:
    """Calibration for one organization. Reads only; every query is org-scoped."""

    if limit < 1:
        raise ValueError("limit must be a positive integer")
    with _tenant_bound(organization_id):
        records, anomalies = _decision_records(organization_id)
        ordered = sorted(
            records.values(),
            key=lambda record: (record.decided_at, record.candidate_id),
            reverse=True,
        )
        sampled = ordered[:limit]
        sampled_records = {record.candidate_id: record for record in sampled}
        annotations = _latest_annotations_before(organization_id, sampled_records)

    decision_counts = {DECISION_ACCEPTED: 0, DECISION_REJECTED: 0, DECISION_SUPERSEDED: 0}
    label_counts = {label: {"n": 0, "accepted": 0, "rejected": 0} for label in LABELS}
    score_values = {DECISION_ACCEPTED: [], DECISION_REJECTED: []}
    scored: list[tuple[float, str]] = []
    without_annotation = 0
    without_score = 0
    for record in sampled:
        decision_counts[record.decision] += 1
        annotation = annotations.get(record.candidate_id)
        if annotation is None:
            without_annotation += 1
            continue
        label = _annotation_label(annotation)
        label_counts[label]["n"] += 1
        label_counts[label][record.outcome] += 1
        score = _support_score(annotation)
        if score is None:
            without_score += 1
            continue
        score_values[record.outcome].append(score)
        scored.append((score, record.outcome))

    labels = {
        label: _label_summary(
            label,
            counts["n"],
            counts["accepted"],
            counts["rejected"],
        )
        for label, counts in label_counts.items()
    }
    return OrganizationCalibration(
        organization_id=organization_id,
        decided=len(records),
        sampled=len(sampled),
        excluded_by_limit=max(0, len(records) - len(sampled)),
        without_pre_decision_annotation=without_annotation,
        conflicting_decisions=anomalies["conflicting_decisions"],
        annotations_without_support_score=without_score,
        decisions={
            "accepted": decision_counts[DECISION_ACCEPTED],
            "rejected": decision_counts[DECISION_REJECTED],
            "superseded_folding_to_rejected": decision_counts[DECISION_SUPERSEDED],
        },
        labels=labels,
        score_distribution={
            DECISION_ACCEPTED: _score_summary(score_values[DECISION_ACCEPTED]),
            DECISION_REJECTED: _score_summary(score_values[DECISION_REJECTED]),
        },
        cut_points=_cut_checks(scored),
    )


def organization_ids() -> list[str]:
    """Every organization id, from the tenant registry, for the all-orgs mode."""

    from users.models import Organization

    return [str(value) for value in Organization.objects.order_by("id").values_list("id", flat=True)]


def calibration_report(
    *, organization_id: str | None = None, limit: int = DEFAULT_LIMIT
) -> CalibrationReport:
    """The full report: one organization, or every organization kept separate.

    The all-orgs mode binds each tenant in turn and emits one block per
    organization that has decisions. It never merges organizations into one
    population and emits no cross-organization totals.
    """

    blocks: list[OrganizationCalibration] = []
    without_decisions = 0
    if organization_id is not None:
        targets = [organization_id]
        mode = "single_organization"
    else:
        targets = organization_ids()
        mode = "all_organizations"
    for target in targets:
        block = calibration_for_organization(organization_id=target, limit=limit)
        if organization_id is None and block.decided == 0:
            without_decisions += 1
            continue
        blocks.append(block)
    return CalibrationReport(
        schema_version=SCHEMA_VERSION,
        generated_at=timezone.now().isoformat(),
        mode=mode,
        limit=limit,
        min_sample=MIN_SAMPLE,
        read_only=True,
        organizations_without_decisions=without_decisions,
        organizations=blocks,
    )


def render_report_table(report: CalibrationReport) -> str:
    """Plain table rendering of the same report dict ``--json`` prints."""

    lines: list[str] = [
        "Triage calibration report (read-only: no cut point, label, candidate or "
        "row is changed)",
        (
            f"mode: {report.mode} | --limit {report.limit} | "
            f"minimum sample per label: {report.min_sample}"
        ),
    ]
    for block in report.organizations:
        lines.append("")
        lines.append(f"organization {block.organization_id}")
        lines.append(
            f"  decided candidates: {block.decided} | sampled: {block.sampled} | "
            f"excluded by --limit: {block.excluded_by_limit} | "
            f"no annotation before the decision: {block.without_pre_decision_annotation}"
        )
        lines.append(
            "  decisions among sampled candidates: "
            f"accepted {block.decisions['accepted']} | "
            f"rejected {block.decisions['rejected']} | "
            f"superseded and folded to rejected "
            f"{block.decisions['superseded_folding_to_rejected']}"
        )
        if block.conflicting_decisions:
            lines.append(
                f"  candidates with both an acceptance and a rejection: "
                f"{block.conflicting_decisions} (left out of the comparison)"
            )
        lines.append("  label n accepted rejected agreement")
        for label in LABELS:
            summary = block.labels[label]
            if summary.agreement_rate is not None:
                agreement = (
                    f"agreement {summary.agreement_rate * 100:.1f}% ({summary.agreement_basis})"
                )
            else:
                agreement = summary.agreement_basis
            lines.append(
                f"  {label} {summary.n} {summary.accepted} {summary.rejected} {agreement}"
            )
            lines.append(f"    {summary.note}")
        lines.append("  support score distribution (annotation detail support_score)")
        for outcome in OUTCOMES:
            summary = block.score_distribution[outcome]
            if summary.n == 0:
                lines.append(f"    {outcome}: none")
                continue
            bucket_text = " ".join(
                f"{edge}:{summary.buckets[edge]}" for edge in SCORE_BUCKETS
            )
            lines.append(
                f"    {outcome}: n={summary.n} min={summary.minimum} max={summary.maximum} "
                f"mean={summary.mean} buckets {bucket_text}"
            )
        for cut_key in sorted(block.cut_points):
            check = block.cut_points[cut_key]
            lines.append(
                f"  cut {check.cut:g} (score below the cut predicts rejection, "
                f"at or above predicts acceptance)"
            )
            for position in check.positions:
                if position.agreement_rate is not None:
                    agreement = f"agreement {position.agreement_rate * 100:.1f}%"
                else:
                    agreement = "agreement: too few to conclude"
                lines.append(
                    f"    {position.cut:.1f}: below {position.below.n} "
                    f"(accepted {position.below.accepted}, rejected {position.below.rejected}) | "
                    f"at-or-above {position.at_or_above.n} "
                    f"(accepted {position.at_or_above.accepted}, "
                    f"rejected {position.at_or_above.rejected}) | {agreement}"
                )
                lines.append(f"      {position.note}")
    if not report.organizations:
        lines.append("")
        lines.append("No organization had a decided candidate.")
    if report.organizations_without_decisions:
        lines.append("")
        lines.append(
            f"organizations with no decided candidate: "
            f"{report.organizations_without_decisions} (reported separately, never merged)"
        )
    return "\n".join(lines) + "\n"
