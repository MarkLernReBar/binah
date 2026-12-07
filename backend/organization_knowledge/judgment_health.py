"""Observability for the Jev judge read path (PRD Section 8).

Three pieces:

* ``log_judge_skip`` — the structured ``okl.judge.skipped`` event with
  ``reason_code``, organization id and job. Real service failures
  (``http_error``, ``bad_response``, ``unconfigured``) log at WARNING;
  availability degradations (``timeout``, ``breaker_open``, ``throttled``,
  ``over_budget``) at INFO; normal-operation skips (``disabled``,
  ``not_needed``) at DEBUG so a default-off org does not flood the log.
* ``health_check`` — one canned query with a known answer. Mocked mode runs
  the plumbing against a scripted transport for CI; ``--live`` runs the same
  canned state against the real service with a real key and reports honestly.
* ``judge_report`` — judged vs skipped reads, skip-reason counts, p50 and p95
  judge latency, tokens and estimated cost, aggregated from the
  ``KnowledgeAccessReceipt.metadata["judge"]`` blocks.

The Slice 1 report covers the rerank job only. Article reads, core-pack reads
and exports are later slices; the report reports them as not yet
instrumented so the daily shape is stable from day one.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from typing import Any

import httpx

from django.utils import timezone

from .brain_core_pack import CORE_PACK_OPERATION
from .judgment import CLIENT, JEV_MODEL_PIN, JudgmentClient
from .judgment_rerank import (
    RERANK_JOB,
    RerankCandidate,
    RerankOutcome,
    judge_metadata,
    rerank_candidates,
)
from .judgment_shadow import DEFAULT_LIMIT, agreement_report
from .models import KnowledgeAccessReceipt

LOGGER = logging.getLogger("okl.judge.skipped")

WARNING_REASONS = frozenset(
    {"http_error", "bad_response", "unconfigured", "credential_rejected", "no_credits"}
)
INFO_REASONS = frozenset(
    {"timeout", "breaker_open", "throttled", "over_budget", "rate_limited", "run_cancelled"}
)

#: The core pack's read operation. It is imported rather than re-typed so the
#: report and the reader cannot drift apart about which receipts to count.
REPORTED_OPERATIONS = ("resolve", "operational_context")

# Canned health fixtures: one query, three candidates, one known top answer.
CANNED_QUERY = "annual renewal price increase"
CANNED_CANDIDATES = (
    RerankCandidate(
        ref="health:renewal-pricing",
        object_type="health_probe",
        subject_ref="health/renewal-pricing",
        text=(
            "Annual renewal pricing for the platform increases 12 percent in "
            "2026, applied at each customer's renewal date."
        ),
    ),
    RerankCandidate(
        ref="health:onboarding-fee",
        object_type="health_probe",
        subject_ref="health/onboarding-fee",
        text="A one-time onboarding fee is charged for new workspace setups.",
    ),
    RerankCandidate(
        ref="health:office-address",
        object_type="health_probe",
        subject_ref="health/office-address",
        text="The headquarters mailing address is 100 Main Street.",
    ),
)
CANNED_PROBABILITIES = (0.97, 0.21, 0.06)
CANNED_EXPECTED_TOP_REF = "health:renewal-pricing"


def log_judge_skip(*, organization_id: str, job: str, reason_code: str) -> None:
    """Emit the ``okl.judge.skipped`` structured event."""
    if reason_code in WARNING_REASONS:
        level = logging.WARNING
    elif reason_code in INFO_REASONS:
        level = logging.INFO
    else:
        level = logging.DEBUG
    LOGGER.log(
        level,
        "jev judge skipped job=%s reason_code=%s organization_id=%s",
        job,
        reason_code,
        organization_id,
        extra={
            "reason_code": reason_code,
            "job": job,
            "organization_id": organization_id,
        },
    )


def _scripted_health_transport() -> httpx.MockTransport:
    """Scripted responses for the canned candidates, in candidate order."""

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        questions = payload.get("questions") or {}
        answers: dict[str, dict[str, Any]] = {}
        for key in questions:
            index = int(key[1:]) if key[1:].isdigit() else -1
            probability = (
                CANNED_PROBABILITIES[index] if 0 <= index < len(CANNED_PROBABILITIES) else 0.5
            )
            answers[key] = {"type": "noul", "noul": probability}
        return httpx.Response(
            200,
            json={
                "model": JEV_MODEL_PIN,
                "answers": answers,
                "usage": {"input_tokens": 512, "output_tokens": 96},
            },
        )

    return httpx.MockTransport(handler)


def health_check(*, live: bool = False) -> dict[str, Any]:
    """One canned query with a known answer, mocked or live.

    Mocked mode answers through a scripted transport so CI proves the
    plumbing (state build, request shape, parse, ordering, deadline) without
    a key. Live mode sends the same canned state to the real service and
    reports the measured outcome honestly; ``top_matches`` is reported, not
    asserted, because the live model may legitimately disagree with the
    scripted expectation.
    """
    started = time.monotonic()
    if live:
        client = CLIENT
        mode = "live"
    else:
        client = JudgmentClient(transport=_scripted_health_transport())
        mode = "mocked"

    def run() -> RerankOutcome:
        return rerank_candidates(
            organization_id="health-check",
            query=CANNED_QUERY,
            candidates=CANNED_CANDIDATES,
            client=client,
        )

    if live:
        outcome = run()
    else:
        from django.test import override_settings

        with override_settings(JEV_DECISIONS_API_KEY="health-check-mocked"):
            outcome = run()

    top_ref = None
    if outcome.applied and outcome.order:
        top_ref = CANNED_CANDIDATES[outcome.order[0]].ref
    result = {
        "mode": mode,
        "ok": bool(outcome.applied and top_ref == CANNED_EXPECTED_TOP_REF),
        **judge_metadata(outcome),
        "top_ref": top_ref,
        "expected_top_ref": CANNED_EXPECTED_TOP_REF,
        "top_matches": top_ref == CANNED_EXPECTED_TOP_REF,
        "total_latency_ms": max(0, int((time.monotonic() - started) * 1000)),
    }
    if outcome.applied is False and outcome.skip_reason:
        log_judge_skip(
            organization_id="health-check",
            job=RERANK_JOB,
            reason_code=outcome.skip_reason,
        )
    return result


def _percentile(values: list[int], fraction: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    position = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return int(ordered[position])


ROUTING_SHADOW_JUDGMENTS = ("aria_platform_intent_route", "aria_company_knowledge_route")


def routing_shadow_reports(*, organization: str) -> dict[str, Any]:
    """Summarize the tenant's newest shadow rows, independently of the daily report."""
    if not organization:
        raise ValueError("Routing shadow reports require an organization.")
    return {
        "window": "newest_shadow_rows",
        "limit": DEFAULT_LIMIT,
        "judgments": {
            name: agreement_report(organization=organization, judgment_name=name).as_payload()
            for name in ROUTING_SHADOW_JUDGMENTS
        },
    }


def judge_report(
    *,
    organization_id: str,
    since: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate one organization's judged vs skipped reads from receipts.

    The report is deliberately tenant-bound: ``organization_id`` is required
    and the read goes through the scoped ``objects`` manager with the tenant
    context bound (and an explicit organization filter, so the tenant
    predicate is visible at the read site in both scoped-manager flag
    states). A cross-organization console rollup would be a separate,
    separately-reviewed surface. Reads only receipts that carry a
    ``metadata["judge"]`` block, so orgs with the flag off contribute nothing
    until they opt in. Every count and latency comes from the receipts
    themselves; nothing is estimated here beyond the ``cost_usd_est`` values
    already stored per receipt.
    """
    from tenancy.context import (
        get_current_organization_id,
        set_current_organization_id,
    )

    previous_bind = get_current_organization_id()
    set_current_organization_id(organization_id)
    try:
        return _judge_report_bound(organization_id=organization_id, since=since)
    finally:
        set_current_organization_id(previous_bind)


def _judge_report_bound(
    *,
    organization_id: str,
    since: datetime | None = None,
) -> dict[str, Any]:
    window_start = since or (timezone.now() - timedelta(hours=24))
    queryset = KnowledgeAccessReceipt.objects.filter(
        organization_id=organization_id,
        operation__in=REPORTED_OPERATIONS,
        created_at__gte=window_start,
        metadata__judge__job=RERANK_JOB,
    )

    judged = 0
    skipped = 0
    latencies: list[int] = []
    skip_reasons: dict[str, int] = {}
    input_tokens = 0
    output_tokens = 0
    cost_usd_est = 0.0
    for row in queryset.iterator(chunk_size=500):
        judge = row.metadata.get("judge") or {}
        status = str(judge.get("status") or "")
        if status == "applied":
            judged += 1
            latencies.append(max(0, int(judge.get("latency_ms") or 0)))
            input_tokens += int(judge.get("input_tokens") or 0)
            output_tokens += int(judge.get("output_tokens") or 0)
            cost_usd_est += float(judge.get("cost_usd_est") or 0.0)
        elif status == "skipped":
            skipped += 1
            reason = str(judge.get("skip_reason") or "unknown")
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
    total_reads = judged + skipped
    # Core-pack reads instrument their own receipts (C3, D50 clause 2(ii)): one
    # receipt per organization per read, ``truncated`` when anything was dropped.
    # The count comes from the receipts themselves -- never from a second counter
    # that could disagree with what the reader wrote.
    core_pack_reads = 0
    core_pack_truncated = 0
    for row in KnowledgeAccessReceipt.objects.filter(
        organization_id=organization_id,
        operation=CORE_PACK_OPERATION,
        created_at__gte=window_start,
    ).iterator(chunk_size=500):
        core_pack_reads += 1
        if row.status == KnowledgeAccessReceipt.Status.TRUNCATED:
            core_pack_truncated += 1

    return {
        "schema_version": "knowledge_judgment_report.v1",
        "window_start": window_start.isoformat(),
        "generated_at": timezone.now().isoformat(),
        "organization_id": organization_id,
        "operations": list(REPORTED_OPERATIONS),
        "reads": {
            "total": total_reads,
            "judged": judged,
            "skipped": skipped,
            "skip_reasons": skip_reasons,
        },
        "judge_latency_ms": {
            "p50": _percentile(latencies, 0.50),
            "p95": _percentile(latencies, 0.95),
        },
        "tokens": {"input": input_tokens, "output": output_tokens},
        "cost_usd_est": round(cost_usd_est, 6),
        "skip_rate": round(skipped / total_reads, 4) if total_reads else 0.0,
        # Later slices (articles, core packs, exports) instrument their own
        # receipts; reported as not yet instrumented so the shape is stable.
        "article_reads": {"status": "not_instrumented", "count": None},
        "articles_omitted_by_budget": {"status": "not_instrumented", "count": None},
        "core_pack_reads": {
            "status": "instrumented",
            "count": core_pack_reads,
            "truncated": core_pack_truncated,
        },
        "exports": {"status": "not_instrumented", "count": None, "bytes": None},
    }
