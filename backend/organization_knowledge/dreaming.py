"""Nightly dreaming: notice patterns in platform state and propose them to the Brain.

Runs on its own schedule family (``organization_knowledge.dreaming``), admitted by the same
``knowledge_consolidation_enabled`` flag but not by accepted knowledge, because it reads
platform state. The family dispatches to the shared nightly leaf with ``job="dreaming"``.

Each night the job reads platform state through the period-reads boundary
(:class:`PeriodReadsLoader`), computes observations through the registered observation
computer, and writes what it noticed into the Company Brain review queue through
:mod:`brain_review`. Nothing it writes is read by ``brain_reads`` until a person accepts it.
The loader and computer are registered by the surfaces that own the platform reads (see
:mod:`organization_knowledge.dreaming_providers`). With no registration, a night with the
flag on is refused with :class:`DreamingProvidersNotRegisteredError` before any read.

Consolidation: an observation is keyed by ``(observation type, surface, population)``. A
repeat of the same key on a later night extends the open proposal with its statement and
its new sources instead of opening a second one, so the queue holds one proposal per
pattern and every read it has cited.

Sources: every proposal names the platform reads it was computed from, one claim per read,
with the read id as ``source_ref``. A proposal that names no read is refused with
:class:`DreamingSourcelessProposalError` before anything is written.

Idempotent per (organization, night): a night already recorded replays its receipt, and a
repeated write never duplicates a claim (each source and statement is deduplicated by its
``source_ref``). Suppressed observations write nothing but are recorded in the night's
receipt, so a quiet night is visible rather than silent.
"""

from __future__ import annotations

import hashlib
import time
from datetime import date, datetime, timedelta, timezone as dt_timezone
from collections.abc import Mapping
from typing import Any

from django.db import connections, transaction
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias

from .brain_review import propose_claim, propose_page
from .consolidation import consolidation_enabled
from .dreaming_providers import (
    READ_WINDOW_WEEKS,
    PeriodReadsLoader,
    PlatformObservation,
    PlatformPeriodRead,
    get_dreaming_providers,
)
from .dreaming_signals import compute_signal_observations, load_signal_reads
from .dreaming_tending import tend_brain
from .lifecycle import _existing_replay, _record_result, _with_receipt
from .models import BrainClaim, BrainPage, BrainPageEdit, BrainReviewDecision
from .services import (
    WRITE_PERMISSION,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _parse_observed_at,
    _request_hash,
    _validate_context,
)

DREAMING_OPERATION = "dream"

_KIND_LABELS = {
    "capacity_over_target": "capacity over target",
    "cadence_over_plan": "cadence over plan",
    "unlinked_accepted_pages": "accepted pages with no links",
    "imported_source_relationship": "approved imports about the same subject",
    "page_edit_churn": "pages edited again and again",
    "review_dismissals": "Brain proposals dismissed",
}

PROPOSAL_BODY = (
    "Proposed by the nightly dreaming job from platform reads. It is not knowledge until a "
    "person accepts it. Each source claim names the read it was computed from, and each "
    "statement claim carries its arithmetic, its falsifier and the reads it cites."
)


class DreamingSourcelessProposalError(KnowledgeServiceError):
    """A proposal that names no platform read is refused, never stored."""


class DreamingUnboundReadError(KnowledgeServiceError):
    """A platform read ran outside its organization's tenant scope, so nothing was proposed."""


def _platform_period_reads_loader() -> PeriodReadsLoader:
    """The registered platform loader. Refuses, naming what to register, when none is set."""

    return get_dreaming_providers().loader


def _checked_reads(
    context: KnowledgeRequestContext, reads: list[PlatformPeriodRead]
) -> list[PlatformPeriodRead]:
    """Refuse, before any write, a read that is not a period read of this organization."""

    for read in reads:
        if not isinstance(read, PlatformPeriodRead):
            raise KnowledgeServiceError("platform reads must be period reads with the read fields")
        if read.organization_id != str(context.organization_id):
            raise KnowledgeServiceError(
                "a platform read belongs to another organization; nothing was proposed"
            )
    return reads


def dreaming_context(*, organization_id: Any, night: date) -> KnowledgeRequestContext:
    """System context for one organization's dreaming run on one night.

    Its request id is its own, so the dreaming receipt never collides with the
    consolidation receipt that shares the nightly task.
    """

    return KnowledgeRequestContext.from_system_principal(
        organization=str(organization_id),
        actor_id="system:organization-knowledge-dreaming",
        permission_scope=(WRITE_PERMISSION,),
        purpose="Nightly dreaming: propose what the platform noticed, with its sources.",
        request_id=f"organization-knowledge-dreaming:{organization_id}:{night.isoformat()}",
        system_actor_reason="TaskOutbox delivered the nightly consolidation family.",
    )


def consolidation_key(observation: PlatformObservation) -> str:
    """The identity two nightly observations share when they describe one pattern."""

    return f"{observation.observation_type}|{observation.surface}|{observation.population_id}"


def _proposal_slug(observation: PlatformObservation) -> str:
    digest = hashlib.sha256(consolidation_key(observation).encode("utf-8")).hexdigest()[:12]
    kind = observation.observation_type.replace("_", "-")
    surface = observation.surface.replace("_", "-")
    return f"dreaming-{kind}-{surface}-{digest}"


def _read_claim_text(read: PlatformPeriodRead) -> str:
    summary = getattr(read, "summary", "")
    if summary:
        return summary
    return (
        f"Read {read.read_id}: week of {read.period_start.isoformat()} to "
        f"{read.period_end.isoformat()}, {read.measured_count} of {read.population_size} "
        f"members measured, actual {read.actual:g} against target {read.target:g}."
    )


def _statement_text(observation: PlatformObservation) -> str:
    parts = [observation.claim]
    arithmetic = observation.arithmetic
    if arithmetic is not None:
        parts.append(
            f"Arithmetic: {arithmetic.window_start.isoformat()} to "
            f"{arithmetic.window_end.isoformat()}, {arithmetic.periods_used} weeks, observed "
            f"{arithmetic.observed_total:g} against target {arithmetic.target_total:g}, "
            f"shortfall {arithmetic.shortfall:g}, over target in {arithmetic.over_periods} of "
            f"{arithmetic.periods_used} weeks."
        )
    parts.append(observation.falsifier)
    parts.append("Computed from: " + ", ".join(read.read_id for read in observation.sources) + ".")
    return " ".join(parts)


def _source_claims(
    context: KnowledgeRequestContext, observation: PlatformObservation
) -> list[dict[str, Any]]:
    if not observation.sources:
        raise DreamingSourcelessProposalError(
            f"observation {observation.observation_id} names no platform read, "
            "so nothing was proposed"
        )
    claims: list[dict[str, Any]] = []
    for read in observation.sources:
        if read.organization_id != str(context.organization_id):
            raise KnowledgeServiceError("a cited read belongs to another organization")
        claims.append(
            {
                "text": _read_claim_text(read),
                "source_ref": read.read_id,
                "observed_at": read.measured_at,
                "confidence": "",
            }
        )
    return claims


def _propose_observation(
    context: KnowledgeRequestContext,
    observation: PlatformObservation,
    *,
    night: date,
    as_of: datetime,
) -> dict[str, Any]:
    """Create or extend the open proposal for one observation. Writes only proposed rows."""

    if observation.organization_id != str(context.organization_id):
        raise KnowledgeServiceError("observation belongs to another organization")
    sources = _source_claims(context, observation)
    statement = {
        "text": _statement_text(observation),
        "source_ref": f"dreaming:{observation.observation_id}:{night.isoformat()}",
        "observed_at": as_of,
        "confidence": "",
    }
    slug = _proposal_slug(observation)
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        # The explicit organization predicate on ``all_objects`` is what scopes this read.
        # ``BrainPage.objects`` is the organization-scoped manager, which returns ``none()``
        # when no ambient tenant is bound; a caller that binds only the database scope (a
        # task leaf, the nightly command after it clears the ContextVar) would then read
        # "no page" and try to create a second page under the same slug.
        page = (
            BrainPage.all_objects.filter(organization_id=context.organization_id)
            .filter(slug=slug)
            .first()
        )
        known_refs: set[str] = set()
        known_texts: set[str] = set()
        dismissed = False
        if page is not None:
            for existing_ref, existing_text, existing_status in (
                BrainClaim.all_objects.filter(
                    organization_id=context.organization_id, page=page
                ).values_list("source_ref", "text", "status")
            ):
                known_refs.add(existing_ref)
                if existing_status != BrainClaim.Status.RETIRED:
                    known_texts.add(existing_text)
            dismissed = BrainReviewDecision.all_objects.filter(
                organization_id=context.organization_id,
                page=page,
                claim__isnull=True,
                outcome=BrainReviewDecision.Outcome.DISMISSED,
            ).exists()

    if page is not None and dismissed:
        return {"slug": slug, "action": "skipped_dismissed", "claims_added": 0}
    if page is None:
        propose_page(
            context,
            page_type="concept",
            title=(
                "Noticed: "
                f"{_KIND_LABELS.get(observation.observation_type, observation.observation_type.replace('_', ' '))}"
                f" in {observation.surface}"
            ),
            slug=slug,
            body=PROPOSAL_BODY,
            as_of=as_of,
            author_kind=BrainPage.AuthorKind.SYSTEM,
            claims=[statement, *sources],
        )
        return {"slug": slug, "action": "created", "claims_added": 1 + len(sources)}

    added = 0
    for claim in (statement, *sources):
        if claim["source_ref"] in known_refs or claim["text"] in known_texts:
            continue
        propose_claim(
            context,
            slug=slug,
            text=claim["text"],
            source_ref=claim["source_ref"],
            observed_at=claim["observed_at"],
            confidence=claim["confidence"],
        )
        added += 1
    return {"slug": slug, "action": "extended" if added else "unchanged", "claims_added": added}


def _record_observation(
    context: KnowledgeRequestContext,
    observation: PlatformObservation,
    *,
    night: date,
    as_of: datetime,
) -> dict[str, Any]:
    outcome: dict[str, Any]
    if observation.status == "suppressed":
        outcome = {"slug": None, "action": "recorded_suppressed", "claims_added": 0}
    else:
        outcome = _propose_observation(context, observation, night=night, as_of=as_of)
    return {
        "observation_id": observation.observation_id,
        "observation_type": observation.observation_type,
        "surface": observation.surface,
        "status": observation.status,
        "statement": observation.claim,
        "source_read_ids": [read.read_id for read in observation.sources],
        "suppression_reasons": list(observation.suppression_reasons),
        **outcome,
    }


def _require_tenant_scope(context: KnowledgeRequestContext, *, using: str) -> None:
    """Refuse a platform read that did not run under this organization's tenant scope.

    Under RLS an unbound read returns zero rows without raising, so an empty result would
    look like a quiet night. The bound scope is read back on the same connection after the
    loader returns, and a mismatch is a typed refusal instead of a completed night.
    """

    with connections[using].cursor() as cursor:
        cursor.execute("SELECT current_setting('app.org_id', true)")
        bound = cursor.fetchone()[0]
    if bound != str(context.organization_id):
        raise DreamingUnboundReadError(
            "platform reads ran outside this organization's tenant scope, so nothing was proposed"
        )


def run_dreaming(
    context: KnowledgeRequestContext,
    *,
    as_of: datetime,
    load_period_reads: PeriodReadsLoader | None = None,
) -> dict[str, Any]:
    """Run one night of dreaming for one organization. Writes Brain proposals only.

    ``load_period_reads`` defaults to the platform adapter. It is read only after the flag
    and the replay check, so a disabled or already-recorded night reads nothing.
    """

    _validate_context(context, write=True)
    as_of = _parse_observed_at(as_of)
    night = as_of.date()
    if not consolidation_enabled(context):
        return {
            "status": "disabled",
            "night": night.isoformat(),
            "observations": [],
            "activates_knowledge": False,
        }
    using = current_tenant_db_alias()
    request_hash = _request_hash(
        DREAMING_OPERATION, str(context.organization_id), night.isoformat()
    )
    started = time.monotonic()
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        replay = _existing_replay(context, operation=DREAMING_OPERATION, request_hash=request_hash)
        if replay is not None:
            # A replayed night returns what it RECORDED (its observations, its
            # tending, its receipt) with the per-call effect counters at zero:
            # this call added no proposal and no claim. Reporting the recorded
            # counters here would claim work this call did not do.
            stored, row = replay
            return _with_receipt(_replayed_result(stored), row)

    # Resolved before the first read, so a night with no registered computer is refused here.
    computer = get_dreaming_providers().computer
    loader = load_period_reads if load_period_reads is not None else _platform_period_reads_loader()
    # Bound like the consolidation reads, so the adapter's queries run under this tenant's scope.
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        platform_reads = loader(context.organization_id, night, weeks=READ_WINDOW_WEEKS)
        _require_tenant_scope(context, using=using)
        signal_reads = load_signal_reads(context.organization_id, night, weeks=READ_WINDOW_WEEKS)
    reads = _checked_reads(context, list(platform_reads))
    signal_reads = _checked_reads(context, list(signal_reads))
    observations = [*computer(reads, as_of), *compute_signal_observations(signal_reads, as_of)]
    recorded = [
        _record_observation(context, observation, night=night, as_of=as_of)
        for observation in observations
    ]
    proposals_created = sum(1 for item in recorded if item["action"] == "created")
    claims_added = sum(item["claims_added"] for item in recorded)
    tending = tend_brain(context, night=night, as_of=as_of).as_dict()
    result = {
        "status": "completed",
        "night": night.isoformat(),
        "read_count": len(reads),
        "signal_read_count": len(signal_reads),
        "observations": recorded,
        "proposals_created": proposals_created,
        "claims_added": claims_added,
        "suppressed_count": sum(1 for item in recorded if item["status"] == "suppressed"),
        "tending": tending,
        "activates_knowledge": False,
    }
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        receipt = _record_result(
            context,
            operation=DREAMING_OPERATION,
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=claims_added + tending["proposed_edits"],
        )
    return _with_receipt(result, receipt)


def _replayed_result(stored: Mapping[str, Any]) -> dict[str, Any]:
    """The recorded result, with the effects of THIS call (none) made explicit."""

    result = dict(stored)
    result["proposals_created"] = 0
    result["claims_added"] = 0
    result["replayed"] = True
    return result


#: An edit's stored status as the morning view names it. An open edit is "waiting".
_EDIT_DECISIONS = {"proposed": "waiting", "accepted": "accepted", "dismissed": "dismissed"}


def _report_changes(
    context: KnowledgeRequestContext, tending: dict[str, Any]
) -> list[dict[str, Any]]:
    """The night's Brain changes in plain words, each with its pages and its current decision.

    The stored receipt says what was proposed. The edit's status is read live, so a change a
    person accepted or dismissed this morning shows as decided, not as still waiting.
    """

    changes = list(tending.get("changes", []))
    if not changes:
        return []
    slugs = {c["page_slug"] for c in changes} | {s for c in changes for s in c["related_slugs"]}
    pages = {
        page.slug: page
        for page in BrainPage.all_objects.filter(
            organization_id=context.organization_id, slug__in=slugs
        )
    }
    edit_ids = [c["edit_id"] for c in changes if c.get("edit_id")]
    statuses = {
        str(edit.id): edit.status
        for edit in BrainPageEdit.all_objects.filter(
            organization_id=context.organization_id, id__in=edit_ids
        )
    }

    def ref(slug: str) -> dict[str, Any]:
        page = pages.get(slug)
        return {
            "slug": slug,
            "title": page.title if page else slug,
            "page_id": str(page.id) if page else None,
        }

    report = []
    for change in changes:
        state = _EDIT_DECISIONS.get(statuses.get(change["edit_id"] or "", ""), None)
        report.append(
            {
                "kind": change["kind"],
                "why": change["why"],
                "note": change["note"],
                "action": change["action"],
                "decision": state or change["action"],
                "pages": [ref(change["page_slug"]), *(ref(s) for s in change["related_slugs"])],
            }
        )
    return report


def nightly_report(context: KnowledgeRequestContext, *, night: date) -> dict[str, Any]:
    """What dreaming noticed on one night, and every proposal it touched, with their claims."""

    using = current_tenant_db_alias()
    request_hash = _request_hash(
        DREAMING_OPERATION, str(context.organization_id), night.isoformat()
    )
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        replay = _existing_replay(context, operation=DREAMING_OPERATION, request_hash=request_hash)
        if replay is None:
            return {
                "night": night.isoformat(),
                "status": "not_run",
                "observations": [],
                "proposals": [],
                "changes": [],
                "brain": None,
            }
        result, _receipt = replay
        slugs = sorted({item["slug"] for item in result["observations"] if item["slug"]})
        pages = list(
            BrainPage.all_objects.filter(organization_id=context.organization_id, slug__in=slugs)
        )
        proposals = []
        for page in pages:
            claims = (
                BrainClaim.all_objects.filter(
                    organization_id=context.organization_id, page=page
                )
                .exclude(source_ref__startswith="brain_page_unlinked:integration-outcome-")
                .order_by("observed_at", "id")
            )
            proposals.append(
                {
                    "slug": page.slug,
                    "title": page.title,
                    "status": page.status,
                    "claims": [
                        {
                            "text": claim.text,
                            "source_ref": claim.source_ref,
                            "observed_at": claim.observed_at.isoformat(),
                            "status": claim.status,
                        }
                        for claim in claims
                    ],
                }
            )
        tending = result.get("tending") or {}
        changes = _report_changes(context, tending)
    return {
        "night": night.isoformat(),
        "status": result["status"],
        "observations": result["observations"],
        "proposals": proposals,
        "changes": changes,
        "brain": (
            {
                "before": tending["before"],
                "after": tending["after"],
                "links_written": tending["links_written"],
                "found": tending["found"],
                "model_turns": tending["model_turns"],
                "phrasing": tending["phrasing"],
            }
            if tending
            else None
        ),
    }


NIGHTLY_REPORT_LOOKBACK_DAYS = 14


def latest_nightly_report(
    context: KnowledgeRequestContext,
    *,
    as_of: datetime | None = None,
    lookback_days: int = NIGHTLY_REPORT_LOOKBACK_DAYS,
) -> dict[str, Any]:
    """The most recent recorded night, or an honest ``not_run`` over the window.

    Reads only: each candidate night reuses :func:`nightly_report`, which replays the
    night's stored receipt. A night that never ran is reported as checked, not invented.
    """

    _validate_context(context, write=False)
    anchor = (as_of or timezone.now()).astimezone(dt_timezone.utc).date()
    checked: list[str] = []
    for offset in range(max(1, lookback_days)):
        night = anchor - timedelta(days=offset)
        report = nightly_report(
            dreaming_context(organization_id=context.organization_id, night=night),
            night=night,
        )
        checked.append(night.isoformat())
        if report["status"] != "not_run":
            return {**report, "checked_nights": checked}
    return {
        "night": None,
        "status": "not_run",
        "observations": [],
        "proposals": [],
        "changes": [],
        "brain": None,
        "checked_nights": checked,
    }


__all__ = [
    "DREAMING_OPERATION",
    "DreamingSourcelessProposalError",
    "DreamingUnboundReadError",
    "PeriodReadsLoader",
    "dreaming_context",
    "latest_nightly_report",
    "nightly_report",
    "run_dreaming",
]
