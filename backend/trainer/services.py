"""Session creation, comparison assignment and the ready-state gate.

Ported from ``backend/trainer/services.py``. Every write opens its own
per-tenant atomic in the body rather than via a decorator, because a decorator
argument is evaluated at import time and cannot carry a per-request tenant
alias (source contract 12). Nested calls from ``trainer.recenter`` therefore
become savepoints rather than a second top-level transaction (contract 13).
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Optional

from django.db import transaction
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias
from users.access_roles import normalize_platform_role, resolve_actor_platform_role
from users.models import Membership

from .models import TrainerComparison, TrainerSession
from .prescreen import session_can_reach_ready

DEFAULT_WEIGHTING_VARIANT_PRESETS: list[dict[str, Any]] = [
    {
        "variant_key": "baseline",
        "label": "Current profile weights",
        "data_source_weights": {},
    },
    {
        "variant_key": "company_story_heavy",
        "label": "Company story heavy",
        "data_source_weights": {
            "company_research": 35,
            "case_studies": 25,
            "value_props": 20,
            "prospect_research": 10,
            "contact_info": 10,
        },
    },
    {
        "variant_key": "prospect_signal_heavy",
        "label": "Prospect signal heavy",
        "data_source_weights": {
            "prospect_research": 35,
            "linkedin_data": 20,
            "contact_info": 15,
            "company_research": 15,
            "industry_research": 15,
        },
    },
    {
        "variant_key": "competitive_heavy",
        "label": "Competitive heavy",
        "data_source_weights": {
            "competitor_data": 30,
            "industry_research": 25,
            "value_props": 20,
            "company_research": 15,
            "prospect_research": 10,
        },
    },
]


def build_weighting_variants(
    *,
    baseline_weights: Optional[Mapping[str, int]] = None,
    include_presets: Optional[Iterable[str]] = None,
) -> list[dict[str, Any]]:
    """The variant set one session offers.

    ``baseline`` carries the CURRENT profile weights when they are known, which
    is what makes a re-centering session a re-centering: it measures movement
    away from where the profile actually is, not from an empty set.
    """

    allowed = set(include_presets or [])
    variants: list[dict[str, Any]] = []
    for preset in DEFAULT_WEIGHTING_VARIANT_PRESETS:
        if allowed and preset["variant_key"] not in allowed:
            continue
        row = dict(preset)
        if preset["variant_key"] == "baseline" and baseline_weights:
            row["data_source_weights"] = dict(baseline_weights)
        variants.append(row)
    return variants


def create_trainer_session(
    *,
    organization,
    context_profile,
    created_by=None,
    purpose: str = TrainerSession.Purpose.INITIAL_CALIBRATION,
    weighting_variants: Optional[list[dict[str, Any]]] = None,
    target_comparisons_per_user: int = 20,
    prescreen_floor_score: int = 60,
) -> TrainerSession:
    if context_profile.organization_id != organization.id:
        raise ValueError("Context profile must belong to the same organization.")

    with transaction.atomic(using=current_tenant_db_alias()):
        return TrainerSession.objects.create(
            organization=organization,
            context_profile=context_profile,
            purpose=purpose,
            status=TrainerSession.Status.GENERATING,
            weighting_variants=weighting_variants or build_weighting_variants(),
            target_comparisons_per_user=target_comparisons_per_user,
            # The floor is what the pre-screen compares each candidate against.
            # It is per session because a stricter round is a legitimate choice,
            # and it is NOT client-settable after creation: a member cannot move
            # the gate they are being measured by.
            prescreen_floor_score=prescreen_floor_score,
            created_by=created_by,
        )


def bulk_create_comparisons(
    *,
    session: TrainerSession,
    rows: list[dict[str, Any]],
) -> list[TrainerComparison]:
    """Assign comparisons to people.

    Deliberately NOT ``bulk_create``: each row is created through ``save()`` so
    ``auto_now_add`` timestamps and any model-level default apply per row, and
    so a failure names the row that failed. ``rows`` come from the generator in
    a caller outside this slice; nothing here validates candidate content, which
    is what the pre-screen is for.
    """

    created: list[TrainerComparison] = []
    with transaction.atomic(using=current_tenant_db_alias()):
        for row in rows:
            created.append(
                TrainerComparison.objects.create(
                    organization=session.organization,
                    session=session,
                    assigned_to=row["assigned_to"],
                    contact_ref=row.get("contact_ref") or {},
                    candidate_a=row.get("candidate_a") or {},
                    candidate_b=row.get("candidate_b") or {},
                    presentation_order_swapped=bool(row.get("presentation_order_swapped")),
                )
            )
    return created


def approve_session_for_client_review(*, session: TrainerSession, approved_by) -> TrainerSession:
    """Operator sign-off. Required before a comparison may be decided at all."""

    session.operator_approved_at = timezone.now()
    session.operator_approved_by = approved_by
    session.save(update_fields=["operator_approved_at", "operator_approved_by", "updated_at"])
    return session


#: Statuses in which a session still accepts pairs. Any later state means work
#: has started: adding a pair to a READY session would change the target a member
#: was measured against, and adding one to an APPLIED session would change a
#: tally that has already been published to the profile.
PAIR_AUTHORING_STATUSES = frozenset(
    {TrainerSession.Status.GENERATING, TrainerSession.Status.PRESCREENING}
)


class PairImportRefused(ValueError):
    """A batch of pairs was refused, naming the row and the reason.

    An exception rather than a per-row skip list: a partially imported batch is
    the state an administrator cannot see from the outside, so the whole request
    fails and the message says which row and what to fix.
    """

    def __init__(self, reason: str, *, index: int | None = None, detail: str = ""):
        self.reason = reason
        self.index = index
        self.detail = detail
        super().__init__(detail or reason)

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"reason": self.reason}
        if self.index is not None:
            payload["index"] = self.index
        if self.detail:
            payload["detail"] = self.detail
        return payload


def session_accepting_pairs(session: TrainerSession) -> tuple[bool, str]:
    """Whether pairs may still be added, and the refusal reason if not."""

    if session.status in PAIR_AUTHORING_STATUSES:
        return True, ""
    return False, "session_not_authoring_pairs"


def resolve_pair_assignee(*, organization, email: str, index: int | None = None):
    """The user an email names, if they may actually decide a pair here.

    Three distinct refusals, because each needs a different fix: an address that
    is not an active member of THIS organization (``assignee_not_a_member``), a
    viewer whose picks the permission layer would refuse
    (``assignee_read_only``), and an address that matches more than one row
    (``assignee_ambiguous``). Assigning a pair to someone who cannot decide it
    creates work that never completes.

    Email is matched case-insensitively and is resolved through ``Membership``,
    never through a payload-supplied organization: the tenant comes from the
    session, and the email only names a person inside it.
    """

    address = str(email or "").strip()
    if not address:
        raise PairImportRefused("assignee_missing", index=index)
    memberships = list(
        Membership.all_objects.filter(
            organization=organization,
            is_active=True,
            user__isnull=False,
            user__email__iexact=address,
        ).select_related("user")[:2]
    )
    if not memberships:
        raise PairImportRefused(
            "assignee_not_a_member",
            index=index,
            detail=f"{address} is not an active member of this organization.",
        )
    if len(memberships) > 1:
        raise PairImportRefused(
            "assignee_ambiguous",
            index=index,
            detail=f"{address} matches more than one member.",
        )
    membership = memberships[0]
    role = resolve_actor_platform_role(actor=membership.user, organization=organization)
    if normalize_platform_role(role) == "viewer":
        raise PairImportRefused(
            "assignee_read_only",
            index=index,
            detail=f"{address} has read-only access and cannot decide a pair.",
        )
    return membership.user


def _candidate(subject: str, body: str, variant_key: str) -> dict[str, Any]:
    candidate: dict[str, Any] = {
        "subject": str(subject or "").strip(),
        "body": str(body or "").strip(),
    }
    key = str(variant_key or "").strip()
    if key:
        candidate["variant_key"] = key
    return candidate


def import_session_comparisons(
    *,
    session: TrainerSession,
    rows: list[dict[str, Any]],
    fallback_assignee,
) -> list[TrainerComparison]:
    """Assign authentic pairs to people, in one transaction.

    ``fallback_assignee`` is who an unaddressed row belongs to: the administrator
    who imported it. Every row is resolved BEFORE any write, so a bad third row
    cannot leave the first two behind.

    Candidate text and ``variant_key`` are the only things a caller contributes
    here. Scores are not accepted, defaults are not invented, and the pair's
    ``prescreen_status`` stays PENDING until the rubric runs — which is what
    makes ``trainer.prescreen`` the only writer of a verdict.
    """

    if not rows:
        raise PairImportRefused("no_comparisons")
    accepting, reason = session_accepting_pairs(session)
    if not accepting:
        raise PairImportRefused(reason)

    prepared: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        email = str(row.get("assigned_to") or "").strip()
        assignee = (
            resolve_pair_assignee(organization=session.organization, email=email, index=index)
            if email
            else fallback_assignee
        )
        prepared.append(
            {
                "assigned_to": assignee,
                "contact_ref": row.get("contact_ref") or {},
                "candidate_a": _candidate(
                    row.get("subject_a"), row.get("body_a"), row.get("variant_key_a")
                ),
                "candidate_b": _candidate(
                    row.get("subject_b"), row.get("body_b"), row.get("variant_key_b")
                ),
                "presentation_order_swapped": bool(row.get("presentation_order_swapped")),
            }
        )
    return bulk_create_comparisons(session=session, rows=prepared)


def try_mark_session_ready(session: TrainerSession) -> tuple[bool, dict[str, Any]]:
    """Promote to READY when the target is met AND an operator approved.

    Only from GENERATING or PRESCREENING: a session already in progress must not
    be pushed backwards to READY by a late pre-screen completion.
    """

    ready, summary = session_can_reach_ready(session)
    if ready and session.status in {
        TrainerSession.Status.GENERATING,
        TrainerSession.Status.PRESCREENING,
    }:
        session.status = TrainerSession.Status.READY
        session.save(update_fields=["status", "updated_at"])
    return ready, summary
