"""Open loops: everything the Brain is waiting on a person for.

``open_loops_page`` is one paged, bounded, receipted read over existing state
tables. ``decide_maintenance_proposal`` is the sole writer in this module: it
records the existing proposal/decision lifecycle only after re-reading current
human authority, grants, revision state, and any claimed effect receipt. There
is no hide flag, parallel lifecycle, or migration.

Source inventory (each source: what it reads, which query, which grant
filter). Per-source caps (``OPEN_LOOPS_SOURCE_CAP``) bound every query, so a
noisy source can never starve the others and the query count is fixed no
matter how many open items exist; a capped source reports ``truncated`` in
the response, never silently.

1. ``inbox`` — "Inbox" (pending candidates awaiting review). Reads
   ``KnowledgeCandidate`` rows that are pending (not accepted, not rejected,
   dependencies available) with ``compiler_key !=
   CORRECTION_COMPILER_KEY``, via the same ``views._pending_candidate_queryset``
   the candidate review queue uses (one query, oldest first, capped). That
   queryset already applies the access-grant rule (matching-projection
   ``Exists`` annotations with ``Q(required_access_grants=[]) |
   Q(required_access_grants__contained_by=grants)``). The latest
   ``KnowledgeTriageAnnotation`` label ("Suggested answer") and, when present,
   the annotation's ``possible_conflicts`` count ride along via
   ``judgment_triage.latest_candidate_labels``.

2. ``matches`` — "Matches to confirm" (identity reviews). Reads the open
   identity review receipts exactly the way ``views._identity_review_receipts``
   derives them (``resolve_identity``/``merge_identity`` receipts with no
   valid decision; fixed query set). Identity projections carry no access
   grants, so no grant join exists to apply here; the endpoint is
   organization-admin only (the strictest permission among its sources), and
   the subjects it names are the same ones the identity review rows already
   expose.

3. ``suggested_fix`` — "Suggested fix" (wiki corrections awaiting a
   decision). The correction flow compiles into the ordinary candidate review
   queue with ``CORRECTION_COMPILER_KEY``, so this is the same pending query
   as source 1 restricted to that compiler, same grant rule.

4. ``clean_up`` — "Suggested clean-up" (open maintenance proposals). Reads
   ``KnowledgeMaintenanceProposal`` rows with no ``KnowledgeMaintenanceDecision``
   row (one ``Exists``-annotated query, oldest first, capped) whose target
   projection is eligible AND covered by the caller's grants
   (``wiki._granted_projections`` ids — the proposals are already built from
   unrestricted claims only, this join is defense in depth). A proposal whose
   target is retracted or invalidated leaves the list through that same
   eligibility filter.

5. ``fresh_look`` — "Needs a fresh look" (stale pages). A page (snapshot
   entity or concept node with at least one caller-readable claim) whose
   readable claims trip the wiki's own staleness rule —
   ``wiki.STALE_CLAIM_DAYS`` applied to claim ``as_of``, the exact rule
   ``wiki._stale_claim_types`` applies, never a second cutoff. Derived from
   ``wiki._granted_projections`` (PR #1988 grant-aware semantics), grouped
   per entity subject key / claim type, with the age anchored on the page's
   oldest readable claim ``as_of`` (the page envelope's
   ``freshness.oldest_claim_as_of``). The page's 200-claim display window is
   a display bound, not the rule.

6. Unknowns on derived claims are intentionally omitted: the only existing
   read path that produces them is per-page (``wiki_page`` unknowns), so an
   aggregate would be a new derivation, not an existing one. Recorded in the
   contract section and the PR body.

Every query filters ``organization_id``; every claim-derived source applies
the caller's access grants before any title, count or age is computed, so a
row about a claim or page the caller cannot read never appears in the
response — or in the receipt, which stores the filtered result. ``item_ref``
values carry only public identifiers (candidate ids and review receipt ids
the existing review rows already expose, public subject slugs, and a digest
of a proposal's canonical target key), never a ``KnowledgeObject``/
``KnowledgeRevision`` id or a foreign-key value.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from datetime import timezone as dt_timezone
from typing import Any, Literal, Mapping

from django.core import signing
from django.db import transaction
from django.db.models import Count, Exists, Min, OuterRef, Q
from django.utils import timezone
from tenancy.connection_manager import current_tenant_db_alias

from ._wiki_catalog_queries import scoped
from .effect_ledger import NON_KNOWLEDGE_CLAIM_TYPES
from .graph_snapshot import entity_subject_key
from .judgment_triage import latest_candidate_labels
from .lifecycle import (
    KnowledgeCurrentRevisionConflict,
    KnowledgeCursorStale,
    _existing_replay,
    _proposal_claim_text,
    _record_result,
    _with_receipt,
)
from .models import (
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRetraction,
    AcceptedKnowledgeRevision,
    KnowledgeAccessReceipt,
    KnowledgeCandidate,
    KnowledgeGraphNode,
    KnowledgeGraphSnapshot,
    KnowledgeMaintenanceDecision,
    KnowledgeMaintenanceProposal,
)
from .services import (
    WRITE_PERMISSION,
    KnowledgeAuthorizationError,
    KnowledgeIdempotencyConflict,
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _normalize,
    _request_hash,
    _sha256,
    _validate_context,
)
from .wiki import (
    CORRECTION_COMPILER_KEY,
    STALE_CLAIM_DAYS,
    _granted_projections,
    _has_hidden_projections,
    _readable_snapshot_view,
    _subject_slug_map,
    subject_slug_for,
)

#: Response bound: ``limit`` values are clamped to this ceiling (400 above).
OPEN_LOOPS_LIMIT_MAX = 200
#: Default page size when the caller passes no ``limit``.
OPEN_LOOPS_LIMIT_DEFAULT = 50
#: Per-source cap: the oldest ``OPEN_LOOPS_SOURCE_CAP`` items of each source
#: enter the merged list; a source with more reports ``truncated``.
OPEN_LOOPS_SOURCE_CAP = 200

_CLEAN_UP_ITEM_REF = re.compile(
    r"^clean_up:(retire|merge|refresh):"
    r"(\d{4}-(?:0[1-9]|1[0-2])-(?:[0-2]\d|3[01])):([0-9a-f]{16})$"
)
_MAINTENANCE_DECISIONS = frozenset({"accept", "reject", "retract", "defer"})
_NON_PERSON_ACTOR_PREFIXES = ("system:", "aria:", "agent:")

#: Source kind keys, in the stable order ``sources[]`` always reports them.
SOURCE_INBOX = "inbox"
SOURCE_MATCHES = "matches"
SOURCE_SUGGESTED_FIX = "suggested_fix"
SOURCE_CLEAN_UP = "clean_up"
SOURCE_FRESH_LOOK = "fresh_look"
SOURCE_KINDS: tuple[str, ...] = (
    SOURCE_INBOX,
    SOURCE_MATCHES,
    SOURCE_SUGGESTED_FIX,
    SOURCE_CLEAN_UP,
    SOURCE_FRESH_LOOK,
)

#: User-facing labels (docs/brain-wiki-vocabulary.md translation map).
SOURCE_LABELS: dict[str, str] = {
    SOURCE_INBOX: "Inbox",
    SOURCE_MATCHES: "Matches to confirm",
    SOURCE_SUGGESTED_FIX: "Suggested fix",
    SOURCE_CLEAN_UP: "Suggested clean-up",
    SOURCE_FRESH_LOOK: "Needs a fresh look",
}


@dataclass(frozen=True)
class OpenLoopLink:
    """Where the UI can open the loop from (existing deep-link forms only)."""

    href: str = ""
    subject_slug: str = ""

    def payload(self) -> dict[str, str]:
        return {"href": self.href, "subject_slug": self.subject_slug}


@dataclass(frozen=True)
class InboxDetail:
    """A pending Inbox item: what the Brain is learning, and its suggested answer."""

    claim_type: str
    subject_ref: str
    text: str
    suggested_answer: str = ""
    possible_conflicts: int | None = None

    def payload(self) -> dict[str, Any]:
        detail: dict[str, Any] = {
            "claim_type": self.claim_type,
            "subject_ref": self.subject_ref,
            "text": self.text,
        }
        if self.suggested_answer:
            detail["suggested_answer"] = self.suggested_answer
        if self.possible_conflicts is not None:
            detail["possible_conflicts"] = self.possible_conflicts
        return detail


@dataclass(frozen=True)
class SuggestedFixDetail:
    """A human-reported correction awaiting review."""

    claim_type: str
    subject_ref: str
    note: str

    def payload(self) -> dict[str, Any]:
        return {
            "claim_type": self.claim_type,
            "subject_ref": self.subject_ref,
            "note": self.note,
        }


@dataclass(frozen=True)
class MatchSubject:
    """One identity of a match to confirm (as the review rows expose them)."""

    object_type: str
    canonical_id: str

    def payload(self) -> dict[str, str]:
        return {"object_type": self.object_type, "canonical_id": self.canonical_id}


@dataclass(frozen=True)
class MatchesDetail:
    """The identities a match-to-confirm asks about."""

    subjects: tuple[MatchSubject, ...] = ()

    def payload(self) -> list[dict[str, str]]:
        return [subject.payload() for subject in self.subjects]


@dataclass(frozen=True)
class CleanUpDetail:
    """One suggested clean-up and why the Nightly review proposed it."""

    action: str
    rationale: str
    subject_ref: str

    def payload(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "rationale": self.rationale,
            "subject_ref": self.subject_ref,
        }


@dataclass(frozen=True)
class FreshLookDetail:
    """A page that needs a fresh look, with its readable claim count."""

    claim_count: int
    active_playbook_bound: bool = False

    def payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"claim_count": self.claim_count}
        if self.active_playbook_bound:
            out["active_playbook_bound"] = True
        return out


_DETAIL_TYPES = (
    InboxDetail,
    SuggestedFixDetail,
    MatchesDetail,
    CleanUpDetail,
    FreshLookDetail,
)


@dataclass(frozen=True)
class OpenLoopItem:
    """One open loop: what it is, how long it has been waiting, where to open it."""

    item_ref: str
    kind: str
    waiting_since: str
    waiting_days: int
    title: str
    detail: InboxDetail | SuggestedFixDetail | MatchesDetail | CleanUpDetail | FreshLookDetail
    link: OpenLoopLink = field(default_factory=OpenLoopLink)

    def payload(self) -> dict[str, Any]:
        return {
            "item_ref": self.item_ref,
            "kind": self.kind,
            "label": SOURCE_LABELS[self.kind],
            "waiting_since": self.waiting_since,
            "waiting_days": self.waiting_days,
            "title": self.title,
            "detail": self.detail.payload(),
            "link": self.link.payload(),
        }


@dataclass(frozen=True)
class OpenLoopSourceSummary:
    """One source's bounded contribution to the page."""

    kind: str
    count: int
    truncated: bool
    reflection_finding_count: int | None = None

    def payload(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "kind": self.kind,
            "count": self.count,
            "truncated": self.truncated,
        }
        if self.reflection_finding_count is not None:
            data["reflection_finding_count"] = self.reflection_finding_count
        return data


@dataclass(frozen=True)
class OpenLoopsPagination:
    """Exact paging metadata, the review endpoints' shape."""

    count: int
    returned_count: int
    page_size: int
    has_more: bool
    next_cursor: str

    def payload(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "returned_count": self.returned_count,
            "page_size": self.page_size,
            "has_more": self.has_more,
            "next_cursor": self.next_cursor,
        }


@dataclass(frozen=True)
class OpenLoopsPage:
    """The full open-loops response payload (before the receipt is attached)."""

    items: tuple[OpenLoopItem, ...]
    sources: tuple[OpenLoopSourceSummary, ...]
    pagination: OpenLoopsPagination

    def payload(self) -> dict[str, Any]:
        return {
            "items": [item.payload() for item in self.items],
            "sources": [source.payload() for source in self.sources],
            "pagination": self.pagination.payload(),
        }


def parse_open_loops_limit(value: Any) -> int:
    """Parse the ``limit`` query parameter (default 50, maximum 200).

    Raises ``ValueError`` on anything that is not an integer between 1 and
    ``OPEN_LOOPS_LIMIT_MAX``; the view maps that to a 400.
    """

    if value in (None, ""):
        return OPEN_LOOPS_LIMIT_DEFAULT
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"limit must be between 1 and {OPEN_LOOPS_LIMIT_MAX}") from exc
    if not 1 <= parsed <= OPEN_LOOPS_LIMIT_MAX:
        raise ValueError(f"limit must be between 1 and {OPEN_LOOPS_LIMIT_MAX}")
    return parsed


# --- source readers ---------------------------------------------------------
#
# Every reader returns ``(items, truncated)`` where ``items`` is at most
# ``OPEN_LOOPS_SOURCE_CAP`` open items ordered oldest-waiting-first, and
# ``truncated`` is True when the source had more. Every query filters
# ``organization_id``; every claim-derived reader applies the caller's access
# grants before any title, count or age is derived.


def _iso_utc(value) -> str:
    """One canonical UTC ISO-8601 form, so sorting by string sorts by time."""

    if timezone.is_aware(value):
        value = value.astimezone(dt_timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=0).isoformat() + "Z"


def _naive_utc(value):
    """The naive-UTC form ``wiki._stale_claim_types`` compares against."""

    if timezone.is_aware(value):
        return value.astimezone(dt_timezone.utc).replace(tzinfo=None)
    return value


def _waiting_days(now, since) -> int:
    return max(0, (now - since).days)


def _human_object_type(object_type: str) -> str:
    return str(object_type or "").replace("_", " ").strip() or "record"


def _cap(rows: list) -> tuple[list, bool]:
    return rows[:OPEN_LOOPS_SOURCE_CAP], len(rows) > OPEN_LOOPS_SOURCE_CAP


def _page_identity_map(context, *, using: str, rows) -> dict[str, tuple[str, str]]:
    """Payload-derived page identity per projection id (see graph_snapshot).

    Rows are ``(projection id, object_type, subject_ref, current revision id)``
    tuples; the payload the current revision carries decides which page the
    record is a member of, so an open-loop link lands on the subject page the
    wiki serves and never on a record's own non-page identity.
    """

    from .graph_snapshot import projection_page_identity

    revision_ids = [row[3] for row in rows if row[3] is not None]
    payloads: dict[Any, Any] = {}
    for start in range(0, len(revision_ids), 10000):
        chunk = revision_ids[start : start + 10000]
        for revision_id, payload in (
            AcceptedKnowledgeRevision.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                id__in=chunk,
            )
            .values_list("id", "payload")
        ):
            payloads[revision_id] = payload
    return {
        str(row[0]): projection_page_identity(row[1], row[2], payloads.get(row[3])) for row in rows
    }


def _entity_keys_of(identities) -> set[str]:
    """Composed page-identity keys, corrupt-free."""

    keys: set[str] = set()
    for identity in identities:
        try:
            keys.add(entity_subject_key(*identity))
        except KnowledgeServiceError:
            # A spelling whose composed key is refused cannot match any page
            # key either, so it is invisible for the same reason it is absent
            # from the snapshot.
            continue
    return keys


def _hidden_correction_subjects(
    context: KnowledgeRequestContext,
    *,
    using: str,
    granted_rows,
) -> set[str]:
    """Claim pages that read as missing for this caller: their corrections too.

    Mirrors the wiki's own page visibility exactly: an entity page whose every
    projection sits behind an unheld grant, and a claim-type page whose every
    claim does, both read as missing subjects. Claim-free pages (playbooks,
    motion briefs, clusters, articles) carry no claim content and stay
    visible, so a correction about one is not a grant leak.
    """

    from .graph_snapshot import _eligible_projections

    eligible_rows = list(
        _eligible_projections(context, using=using).values_list(
            "id", "object_type", "subject_ref", "current_revision_id"
        )
    )
    granted_ids = {row[0] for row in granted_rows}
    if all(row[0] in granted_ids for row in eligible_rows):
        return set()
    hidden = _entity_keys_of(
        _page_identity_map(context, using=using, rows=eligible_rows).values()
    ) - _entity_keys_of(_page_identity_map(context, using=using, rows=granted_rows).values())
    granted_projection_ids = [row[0] for row in granted_rows]
    granted_types: set[str] = set()
    for start in range(0, len(granted_projection_ids), 10000):
        chunk = granted_projection_ids[start : start + 10000]
        granted_types.update(
            row[0]
            for row in AcceptedKnowledgeRevision.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                projection_id__in=chunk,
            )
            .values_list("claim_type")
            .distinct()
        )
    eligible_projection_ids = [row[0] for row in eligible_rows]
    eligible_types: set[str] = set()
    for start in range(0, len(eligible_projection_ids), 10000):
        chunk = eligible_projection_ids[start : start + 10000]
        eligible_types.update(
            row[0]
            for row in AcceptedKnowledgeRevision.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                projection_id__in=chunk,
            )
            .values_list("claim_type")
            .distinct()
        )
    hidden.update(f"claim_type:{claim_type}" for claim_type in eligible_types - granted_types)
    return hidden


def _queue_items(
    context: KnowledgeRequestContext,
    *,
    now,
    corrections_only: bool,
    hidden_correction_subjects: set[str],
) -> tuple[list[OpenLoopItem], bool]:
    """Inbox and Suggested-fix items: one grant-filtered pending query.

    Sources 1 and 3 share the candidate review queue's own pending queryset
    (``views._pending_candidate_queryset``: not accepted, not rejected,
    dependencies available, matching-projection grant rule) so a loop about a
    claim the caller cannot read is absent here exactly as it is absent from
    the queue itself. ``corrections_only`` selects the correction compiler's
    candidates; the complement is the Inbox. Corrections additionally drop
    subjects whose page reads as missing for this caller (every claim behind
    an unheld grant), mirroring the wiki page's own visibility.
    """

    from .views import _pending_candidate_queryset

    queryset = _pending_candidate_queryset(context)
    if corrections_only:
        queryset = (
            queryset.filter(compiler_key=CORRECTION_COMPILER_KEY)
            .exclude(subject_ref__in=sorted(hidden_correction_subjects))
            .order_by("created_at", "id")
        )
    else:
        queryset = queryset.filter(~Q(compiler_key=CORRECTION_COMPILER_KEY)).order_by(
            "created_at", "id"
        )
    # Two-phase fetch: select only the bounded pending ids first so the anti-join
    # against accepted revisions can stay an Index Only Scan over
    # ``ok_cand_org_created_idx`` + ``ok_rev_org_candidate_idx`` without pulling
    # wide JSONB ``payload`` heap rows for every already-accepted candidate.
    pending_ids = list(queryset.values_list("id", flat=True)[: OPEN_LOOPS_SOURCE_CAP + 1])
    pending_ids, truncated = _cap(pending_ids)
    if not pending_ids:
        return [], False
    rows = list(
        scoped(KnowledgeCandidate, context)
        .filter(id__in=pending_ids)
        .order_by("created_at", "id")
        .values("id", "created_at", "claim_type", "subject_ref", "payload")
    )
    if corrections_only:
        items = [
            OpenLoopItem(
                item_ref=f"suggested_fix:{row['id']}",
                kind=SOURCE_SUGGESTED_FIX,
                waiting_since=_iso_utc(row["created_at"]),
                waiting_days=_waiting_days(now, row["created_at"]),
                title=_correction_title(row["payload"]),
                detail=SuggestedFixDetail(
                    claim_type=row["claim_type"],
                    subject_ref=row["subject_ref"],
                    note=_correction_note(row["payload"]),
                ),
                link=OpenLoopLink(href=f"/api/v1/organization-knowledge/candidates/{row['id']}/"),
            )
            for row in rows
        ]
        return items, truncated
    labels = latest_candidate_labels(context, [row["id"] for row in rows])
    items = [
        OpenLoopItem(
            item_ref=f"inbox:{row['id']}",
            kind=SOURCE_INBOX,
            waiting_since=_iso_utc(row["created_at"]),
            waiting_days=_waiting_days(now, row["created_at"]),
            title=_proposal_claim_text(row["payload"], claim_type=row["claim_type"]),
            detail=InboxDetail(
                claim_type=row["claim_type"],
                subject_ref=row["subject_ref"],
                text=_proposal_claim_text(row["payload"], claim_type=row["claim_type"]),
                suggested_answer=(labels[str(row["id"])].label if str(row["id"]) in labels else ""),
                possible_conflicts=_possible_conflicts_count(labels.get(str(row["id"]))),
            ),
            link=OpenLoopLink(href=f"/api/v1/organization-knowledge/candidates/{row['id']}/"),
        )
        for row in rows
    ]
    return items, truncated


def _correction_note(payload: Any) -> str:
    if isinstance(payload, dict):
        return str(payload.get("correction_note") or "").strip()[:2000]
    return ""


def _correction_title(payload: Any) -> str:
    note = _correction_note(payload)
    if note:
        return note[:200]
    return "Correction to a wiki page claim"


def _possible_conflicts_count(annotation) -> int | None:
    """The triage annotation's possible-conflicts count, never its ids."""

    if annotation is None:
        return None
    detail = getattr(annotation, "detail", None)
    conflicts = detail.get("possible_conflicts") if isinstance(detail, dict) else None
    if not isinstance(conflicts, list) or not conflicts:
        return None
    return len(conflicts)


def _matches_items(
    context: KnowledgeRequestContext,
    *,
    now,
) -> tuple[list[OpenLoopItem], bool]:
    """Matches-to-confirm items: the open identity review receipts.

    Source 2 reuses ``views._identity_review_receipts`` verbatim — the same
    open-set derivation the identity review list serves (resolve receipts
    with no valid decision, plus reversible merges). Identity projections
    carry no access grants, so no grant join exists to apply; the endpoint's
    admin permission bounds this source exactly as the review list does.
    """

    from .views import _identity_review_receipts

    receipts = _identity_review_receipts(context.organization_id)
    receipts = sorted(receipts, key=lambda row: (row.created_at, row.id))
    receipts, truncated = _cap(receipts)
    items = []
    for receipt in receipts:
        payload = receipt.result_payload if isinstance(receipt.result_payload, dict) else {}
        subjects = tuple(
            MatchSubject(
                object_type=str(subject.get("object_type") or ""),
                canonical_id=str(subject.get("canonical_id") or ""),
            )
            for candidate in payload.get("candidates", [])
            if isinstance(candidate, dict)
            and isinstance(candidate.get("subject"), dict)
            and (subject := candidate["subject"])
        )
        first_type = subjects[0].object_type if subjects else ""
        items.append(
            OpenLoopItem(
                item_ref=f"matches:{receipt.id}",
                kind=SOURCE_MATCHES,
                waiting_since=_iso_utc(receipt.created_at),
                waiting_days=_waiting_days(now, receipt.created_at),
                title=(
                    f"Are these the same {_human_object_type(first_type)}?"
                    if subjects
                    else "Match to confirm"
                ),
                detail=MatchesDetail(subjects=subjects),
                link=OpenLoopLink(
                    href=f"/api/v1/organization-knowledge/identity-reviews/{receipt.id}/"
                ),
            )
        )
    return items, truncated


def _maintenance_item_ref(*, kind: str, run_day: date, target_key: str) -> str:
    """Return the existing opaque proposal reference from canonical fields."""

    return f"clean_up:{kind}:{run_day.isoformat()}:{_sha256(target_key)[:16]}"


def _clean_up_items(
    context: KnowledgeRequestContext,
    *,
    now,
    using: str,
    slug_map: dict[str, str],
) -> tuple[list[OpenLoopItem], bool]:
    """Suggested-clean-up items: open maintenance proposals.

    Source 4 reads proposals with no decision row whose target projection is
    BOTH eligible and covered by the caller's grants. Proposals are already
    built from unrestricted claims only; re-checking grants and eligibility
    here is defense in depth, and it is also what removes a proposal whose
    target claim was retracted, invalidated or superseded away: the target
    falls out of the granted eligible set, so the proposal leaves this list
    (the proposal row itself is retained by design). The loop closes with
    its subject, not through a hide flag.
    """

    decided = (
        KnowledgeMaintenanceDecision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            proposal_id=OuterRef("pk"),
        )
        .order_by()
    )
    granted_target = (
        _granted_projections(context, using=using)
        .filter(pk=OuterRef("target_projection_id"))
        .order_by()
    )
    rows = list(
        KnowledgeMaintenanceProposal.objects.using(using)
        .filter(organization_id=context.organization_id)
        .filter(Exists(granted_target))
        .filter(~Exists(decided))
        .order_by("created_at", "id")
        .values("kind", "created_at", "rationale", "target_key", "run_day", "target_projection_id")[
            : OPEN_LOOPS_SOURCE_CAP + 1
        ]
    )
    rows, truncated = _cap(rows)
    if not rows:
        return [], False
    matched_ids = list({row["target_projection_id"] for row in rows})
    target_rows = list(
        AcceptedKnowledgeProjection.objects.using(using)
        .filter(organization_id=context.organization_id, id__in=matched_ids)
        .values_list("id", "object_type", "subject_ref", "current_revision_id")
    )
    page_identities = _page_identity_map(context, using=using, rows=target_rows)
    projection_subject = {
        str(projection_id): (
            page_identities[str(projection_id)],
            subject_ref,
        )
        for projection_id, _object_type, subject_ref, _revision_id in target_rows
    }
    items = []
    for row in rows:
        # ``target_key`` is ``<projection>:<revision>[>merge_into]`` — an
        # internal reference. The item_ref carries only its digest.
        subject = projection_subject.get(str(row["target_projection_id"]))
        entity_key = entity_subject_key(*subject[0]) if subject is not None else ""
        slug = slug_map.get(entity_key) or subject_slug_for(entity_key) if entity_key else ""
        items.append(
            OpenLoopItem(
                item_ref=_maintenance_item_ref(
                    kind=str(row["kind"]),
                    run_day=row["run_day"],
                    target_key=str(row["target_key"]),
                ),
                kind=SOURCE_CLEAN_UP,
                waiting_since=_iso_utc(row["created_at"]),
                waiting_days=_waiting_days(now, row["created_at"]),
                title=_clean_up_title(row["kind"], row["rationale"]),
                detail=CleanUpDetail(
                    action=row["kind"],
                    rationale=str(row["rationale"])[:2000],
                    subject_ref=subject[1] if subject is not None else "",
                ),
                link=OpenLoopLink(subject_slug=slug),
            )
        )
    return items, truncated


def _clean_up_title(kind: str, rationale: str) -> str:
    label = {
        KnowledgeMaintenanceProposal.Kind.RETIRE: "Consider retiring this claim",
        KnowledgeMaintenanceProposal.Kind.MERGE: "Possible duplicate claims",
        KnowledgeMaintenanceProposal.Kind.REFRESH: "Claim needs a fresh look",
    }.get(kind, "Suggested clean-up")
    text = str(rationale or "").strip()
    return f"{label}: {text[:160]}" if text else label


@dataclass(frozen=True)
class _LockedMaintenanceState:
    proposal: KnowledgeMaintenanceProposal
    target_projection: AcceptedKnowledgeProjection
    target_revision: AcceptedKnowledgeRevision
    merge_projection: AcceptedKnowledgeProjection | None = None
    merge_revision: AcceptedKnowledgeRevision | None = None


def _current_human_decision_context(
    context: KnowledgeRequestContext,
) -> KnowledgeRequestContext:
    """Re-read the human administrator and grants at the decision boundary."""

    if context.actor_id.lower().startswith(_NON_PERSON_ACTOR_PREFIXES):
        raise KnowledgeAuthorizationError(
            "maintenance decisions require a current human administrator"
        )

    from users.command_center_service import (
        find_command_center_organization_by_id,
        find_command_center_user_by_id,
        resolve_active_membership_admin_authority,
    )

    from .access_grants import effective_access_grants

    organization = find_command_center_organization_by_id(str(context.organization_id))
    actor = find_command_center_user_by_id(context.actor_id)
    authority = resolve_active_membership_admin_authority(
        organization=organization,
        actor=actor,
    )
    if authority is None or authority.user_id != context.actor_id:
        raise KnowledgeAuthorizationError(
            "current organization-admin membership is required"
        )
    return replace(
        context,
        actor_id=authority.user_id,
        access_grants=effective_access_grants(
            organization=organization,
            actor=actor,
        ),
    )


def _parse_maintenance_item_ref(item_ref: str) -> tuple[str, date]:
    match = _CLEAN_UP_ITEM_REF.fullmatch(item_ref)
    if match is None:
        raise KnowledgeNotFound("maintenance proposal not found")
    try:
        run_day = date.fromisoformat(match.group(2))
    except ValueError as exc:
        raise KnowledgeNotFound("maintenance proposal not found") from exc
    return match.group(1), run_day


def _lock_maintenance_proposal(
    context: KnowledgeRequestContext,
    *,
    item_ref: str,
    using: str,
) -> KnowledgeMaintenanceProposal:
    """Resolve the truncated digest without ever guessing through a collision."""

    kind, run_day = _parse_maintenance_item_ref(item_ref)
    candidates = list(
        KnowledgeMaintenanceProposal.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            kind=kind,
            run_day=run_day,
        )
        .values("id", "kind", "run_day", "target_key")
    )
    matching_ids = [
        row["id"]
        for row in candidates
        if _maintenance_item_ref(
            kind=str(row["kind"]),
            run_day=row["run_day"],
            target_key=str(row["target_key"]),
        )
        == item_ref
    ]
    if not matching_ids:
        raise KnowledgeNotFound("maintenance proposal not found")
    if len(matching_ids) != 1:
        raise KnowledgeServiceError("maintenance item reference is ambiguous")
    proposal = (
        KnowledgeMaintenanceProposal.objects.using(using)
        .select_for_update()
        .filter(
            organization_id=context.organization_id,
            id=matching_ids[0],
        )
        .first()
    )
    if proposal is None or _maintenance_item_ref(
        kind=proposal.kind,
        run_day=proposal.run_day,
        target_key=proposal.target_key,
    ) != item_ref:
        raise KnowledgeIdempotencyConflict(
            "maintenance proposal changed while the decision was being resolved"
        )
    return proposal


def _projection_required_grants(
    projection: AcceptedKnowledgeProjection,
) -> frozenset[str]:
    raw = projection.required_access_grants
    if (
        not isinstance(raw, list)
        or any(not isinstance(value, str) or not value.strip() for value in raw)
        or raw != sorted(set(raw))
    ):
        raise KnowledgeNotFound("maintenance proposal not found")
    return frozenset(raw)


def _lock_maintenance_state(
    context: KnowledgeRequestContext,
    *,
    proposal: KnowledgeMaintenanceProposal,
    using: str,
) -> _LockedMaintenanceState:
    target_revision = (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            id=proposal.target_revision_id,
            projection_id=proposal.target_projection_id,
        )
        .first()
    )
    if target_revision is None:
        raise KnowledgeNotFound("maintenance proposal target not found")

    merge_revision = None
    if proposal.kind == KnowledgeMaintenanceProposal.Kind.MERGE:
        merge_revision = (
            AcceptedKnowledgeRevision.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                id=proposal.merge_into_revision_id,
            )
            .first()
        )
        if (
            merge_revision is None
            or merge_revision.id == target_revision.id
            or merge_revision.projection_id == target_revision.projection_id
        ):
            raise KnowledgeNotFound("maintenance merge destination not found")
    elif proposal.merge_into_revision_id is not None:
        raise KnowledgeNotFound("maintenance proposal target not found")

    projection_ids = {target_revision.projection_id}
    if merge_revision is not None:
        projection_ids.add(merge_revision.projection_id)
    projections = {
        projection.id: projection
        for projection in (
            AcceptedKnowledgeProjection.objects.using(using)
            .select_for_update()
            .filter(
                organization_id=context.organization_id,
                id__in=projection_ids,
            )
            .order_by("id")
        )
    }
    target_projection = projections.get(target_revision.projection_id)
    merge_projection = (
        projections.get(merge_revision.projection_id)
        if merge_revision is not None
        else None
    )
    if target_projection is None or (
        merge_revision is not None and merge_projection is None
    ):
        raise KnowledgeNotFound("maintenance proposal target not found")

    current_grants = frozenset(context.access_grants)
    for projection in (target_projection, merge_projection):
        if projection is None:
            continue
        if not _projection_required_grants(projection).issubset(current_grants):
            raise KnowledgeNotFound("maintenance proposal not found")

    return _LockedMaintenanceState(
        proposal=proposal,
        target_projection=target_projection,
        target_revision=target_revision,
        merge_projection=merge_projection,
        merge_revision=merge_revision,
    )


def _revision_is_invalidated(
    context: KnowledgeRequestContext,
    *,
    revision_id: uuid.UUID,
    using: str,
) -> bool:
    return AcceptedKnowledgeInvalidation.objects.using(using).filter(
        organization_id=context.organization_id,
        revision_id=revision_id,
    ).exists()


def _require_current_target(
    context: KnowledgeRequestContext,
    *,
    state: _LockedMaintenanceState,
    using: str,
) -> None:
    if state.target_projection.current_revision_id != state.target_revision.id:
        raise KnowledgeCurrentRevisionConflict(
            expected=str(state.target_revision.id),
            current=(
                str(state.target_projection.current_revision_id)
                if state.target_projection.current_revision_id
                else None
            ),
        )
    if (
        state.target_projection.status
        != AcceptedKnowledgeProjection.Status.ACTIVE
        or _revision_is_invalidated(
            context,
            revision_id=state.target_revision.id,
            using=using,
        )
    ):
        raise KnowledgeServiceError(
            "maintenance proposal target state changed; reload before deciding"
        )
    _require_current_merge_destination(context, state=state, using=using)


def _require_current_merge_destination(
    context: KnowledgeRequestContext,
    *,
    state: _LockedMaintenanceState,
    using: str,
) -> None:
    if state.merge_revision is None:
        return
    if (
        state.merge_projection is None
        or state.merge_projection.current_revision_id != state.merge_revision.id
        or state.merge_projection.status != AcceptedKnowledgeProjection.Status.ACTIVE
        or _revision_is_invalidated(
            context,
            revision_id=state.merge_revision.id,
            using=using,
        )
    ):
        raise KnowledgeServiceError(
            "maintenance merge destination changed; reload before deciding"
        )


def _original_effect_receipt(
    context: KnowledgeRequestContext,
    *,
    proposal: KnowledgeMaintenanceProposal,
    action_receipt_id: uuid.UUID,
    using: str,
) -> KnowledgeAccessReceipt:
    receipt = (
        KnowledgeAccessReceipt.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            id=action_receipt_id,
        )
        .first()
    )
    if receipt is None:
        raise KnowledgeNotFound("maintenance action receipt not found")
    payload = receipt.result_payload
    if (
        receipt.status != KnowledgeAccessReceipt.Status.SUCCEEDED
        or not receipt.request_hash
        or not isinstance(payload, Mapping)
        or receipt.result_hash != _sha256(payload)
        or WRITE_PERMISSION not in receipt.permission_scope
        or receipt.created_at < proposal.created_at
    ):
        raise KnowledgeServiceError("maintenance action receipt is not valid effect proof")
    original = (
        KnowledgeAccessReceipt.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            operation=receipt.operation,
            request_hash=receipt.request_hash,
            status=KnowledgeAccessReceipt.Status.SUCCEEDED,
        )
        .order_by("created_at", "id")
        .first()
    )
    if original is None or original.id != receipt.id:
        raise KnowledgeAuthorizationError(
            "maintenance acceptance requires the original effect receipt"
        )
    if original.actor_id != context.actor_id:
        raise KnowledgeAuthorizationError(
            "the maintenance reviewer must be the actor who performed the effect"
        )
    return original


def _require_retraction_effect(
    context: KnowledgeRequestContext,
    *,
    state: _LockedMaintenanceState,
    receipt: KnowledgeAccessReceipt,
    using: str,
) -> None:
    payload = receipt.result_payload
    if (
        receipt.operation != "retract_accepted"
        or str(payload.get("projection_id") or "") != str(state.target_projection.id)
        or str(payload.get("accepted_revision_id") or "")
        != str(state.target_revision.id)
        or payload.get("status") != "retracted"
    ):
        raise KnowledgeServiceError(
            "maintenance action receipt does not prove the proposed retraction"
        )
    retraction = (
        AcceptedKnowledgeRetraction.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            projection_id=state.target_projection.id,
            revision_id=state.target_revision.id,
            request_hash=receipt.request_hash,
        )
        .first()
    )
    if retraction is None or retraction.created_at < state.proposal.created_at:
        raise KnowledgeServiceError(
            "maintenance action receipt has no matching persisted retraction"
        )
    if state.target_projection.current_revision_id != state.target_revision.id:
        raise KnowledgeCurrentRevisionConflict(
            expected=str(state.target_revision.id),
            current=(
                str(state.target_projection.current_revision_id)
                if state.target_projection.current_revision_id
                else None
            ),
        )
    if (
        state.target_projection.status
        != AcceptedKnowledgeProjection.Status.RETRACTED
        or _revision_is_invalidated(
            context,
            revision_id=state.target_revision.id,
            using=using,
        )
    ):
        raise KnowledgeServiceError(
            "maintenance retraction is no longer the current persisted effect"
        )
    _require_current_merge_destination(context, state=state, using=using)


def _require_refresh_effect(
    context: KnowledgeRequestContext,
    *,
    state: _LockedMaintenanceState,
    receipt: KnowledgeAccessReceipt,
    using: str,
) -> None:
    payload = receipt.result_payload
    try:
        replacement_id = uuid.UUID(str(payload.get("accepted_revision_id") or ""))
    except (TypeError, ValueError) as exc:
        raise KnowledgeServiceError(
            "maintenance action receipt does not identify a replacement revision"
        ) from exc
    if (
        receipt.operation != "publish_accepted"
        or str(payload.get("projection_id") or "") != str(state.target_projection.id)
        or payload.get("status") != "accepted"
    ):
        raise KnowledgeServiceError(
            "maintenance action receipt does not prove the proposed refresh"
        )
    replacement = (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            id=replacement_id,
            projection_id=state.target_projection.id,
            supersedes_revision_id=state.target_revision.id,
            request_hash=receipt.request_hash,
        )
        .first()
    )
    if replacement is None or replacement.created_at < state.proposal.created_at:
        raise KnowledgeServiceError(
            "maintenance action receipt has no matching persisted refresh"
        )
    if state.target_projection.current_revision_id != replacement.id:
        raise KnowledgeCurrentRevisionConflict(
            expected=str(replacement.id),
            current=(
                str(state.target_projection.current_revision_id)
                if state.target_projection.current_revision_id
                else None
            ),
        )
    if (
        state.target_projection.status != AcceptedKnowledgeProjection.Status.ACTIVE
        or _revision_is_invalidated(
            context,
            revision_id=state.target_revision.id,
            using=using,
        )
        or _revision_is_invalidated(
            context,
            revision_id=replacement.id,
            using=using,
        )
    ):
        raise KnowledgeServiceError(
            "maintenance refresh is no longer the current persisted effect"
        )


def _require_action_effect(
    context: KnowledgeRequestContext,
    *,
    state: _LockedMaintenanceState,
    action_receipt_id: uuid.UUID,
    using: str,
) -> KnowledgeAccessReceipt:
    receipt = _original_effect_receipt(
        context,
        proposal=state.proposal,
        action_receipt_id=action_receipt_id,
        using=using,
    )
    if state.proposal.kind in {
        KnowledgeMaintenanceProposal.Kind.RETIRE,
        KnowledgeMaintenanceProposal.Kind.MERGE,
    }:
        _require_retraction_effect(context, state=state, receipt=receipt, using=using)
    elif state.proposal.kind == KnowledgeMaintenanceProposal.Kind.REFRESH:
        _require_refresh_effect(context, state=state, receipt=receipt, using=using)
    else:
        raise KnowledgeServiceError("maintenance proposal kind is unsupported")
    return receipt


def _maintenance_result_with_receipt(
    result: Mapping[str, Any],
    receipt: KnowledgeAccessReceipt,
) -> dict[str, Any]:
    return {
        **dict(result),
        "receipt": {
            "receipt_id": str(receipt.id),
            "request_id": receipt.request_id,
            "operation": receipt.operation,
            "status": receipt.status,
            "created_at": receipt.created_at.isoformat(),
        },
    }


def decide_maintenance_proposal(
    context: KnowledgeRequestContext,
    *,
    item_ref: str,
    decision: Literal["accept", "reject", "retract", "defer"],
    reason: str,
    action_receipt_id: uuid.UUID | str | None,
) -> dict[str, Any]:
    """Record one governed answer to an existing maintenance proposal.

    Acceptance records only an already-completed, independently receipted
    effect. Dismissal records no knowledge mutation, and defer records only its
    auditable access receipt so the proposal remains open.
    """

    _validate_context(context, write=True)
    item_ref = _normalize(item_ref, "item_ref", max_length=255)
    normalized_decision = str(decision or "").strip().lower()
    if normalized_decision not in _MAINTENANCE_DECISIONS:
        raise KnowledgeServiceError("decision must be accept, reject, retract, or defer")
    reason = _normalize(reason, "reason", max_length=1000)
    parsed_action_receipt_id = None
    if normalized_decision == "accept":
        if action_receipt_id is None:
            raise KnowledgeServiceError("accept requires an action receipt")
        try:
            parsed_action_receipt_id = uuid.UUID(str(action_receipt_id))
        except (TypeError, ValueError) as exc:
            raise KnowledgeServiceError("action_receipt_id must be a UUID") from exc
    elif action_receipt_id is not None:
        raise KnowledgeServiceError("only accept may name an action receipt")

    started = time.monotonic()
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        current_context = _current_human_decision_context(context)
        proposal = _lock_maintenance_proposal(
            current_context,
            item_ref=item_ref,
            using=using,
        )
        state = _lock_maintenance_state(
            current_context,
            proposal=proposal,
            using=using,
        )
        request_hash = _request_hash(
            "decide_maintenance_proposal",
            str(current_context.organization_id),
            current_context.actor_id,
            list(current_context.access_grants),
            item_ref,
            normalized_decision,
            reason,
            str(parsed_action_receipt_id) if parsed_action_receipt_id else None,
        )

        effect_receipt = None
        if normalized_decision == "accept":
            effect_receipt = _require_action_effect(
                current_context,
                state=state,
                action_receipt_id=parsed_action_receipt_id,
                using=using,
            )
            outcome = KnowledgeMaintenanceDecision.Outcome.ACTIONED
        elif normalized_decision in {"reject", "retract"}:
            _require_current_target(current_context, state=state, using=using)
            outcome = KnowledgeMaintenanceDecision.Outcome.DISMISSED
        else:
            _require_current_target(current_context, state=state, using=using)
            outcome = "deferred"

        replay = _existing_replay(
            current_context,
            operation="decide_maintenance_proposal",
            request_hash=request_hash,
            bind_access_grants=True,
        )
        if replay is not None:
            return _maintenance_result_with_receipt(*replay)

        previous_decision = (
            KnowledgeMaintenanceDecision.objects.using(using)
            .select_for_update()
            .filter(
                organization_id=current_context.organization_id,
                proposal_id=proposal.id,
            )
            .first()
        )
        if previous_decision is not None:
            raise KnowledgeIdempotencyConflict(
                "maintenance proposal already has a terminal decision"
            )

        result = {
            "item_ref": item_ref,
            "decision": normalized_decision,
            "outcome": outcome,
            "action_receipt_id": (
                str(effect_receipt.id) if effect_receipt is not None else None
            ),
        }
        metadata = {
            "proposal_id": str(proposal.id),
            "item_ref": item_ref,
            "decision": normalized_decision,
            "reason": reason,
            "target_projection_id": str(proposal.target_projection_id),
            "target_revision_id": str(proposal.target_revision_id),
            "action_receipt_id": result["action_receipt_id"],
        }

        if normalized_decision == "accept":
            KnowledgeMaintenanceDecision.objects.using(using).create(
                organization_id=current_context.organization_id,
                proposal=proposal,
                outcome=outcome,
                actor_id=current_context.actor_id,
                receipt_ref=str(effect_receipt.id),
            )
            decision_receipt = _record_result(
                current_context,
                operation="decide_maintenance_proposal",
                request_hash=request_hash,
                result=result,
                started=started,
                object_count=1,
                # The receipt links a SOURCE revision (KnowledgeRevision), which
                # organization_knowledge_validate_links() enforces. proposal
                # .target_revision_id is an AcceptedKnowledgeRevision id, so
                # linking it directly made every accept/reject/defer fail closed.
                target_revision_id=(
                    state.target_revision.candidate.source_revision_id
                ),
                metadata=metadata,
                bind_access_grants=True,
            )
        else:
            decision_receipt = _record_result(
                current_context,
                operation="decide_maintenance_proposal",
                request_hash=request_hash,
                result=result,
                started=started,
                object_count=(0 if normalized_decision == "defer" else 1),
                # The receipt links a SOURCE revision (KnowledgeRevision), which
                # organization_knowledge_validate_links() enforces. proposal
                # .target_revision_id is an AcceptedKnowledgeRevision id, so
                # linking it directly made every accept/reject/defer fail closed.
                target_revision_id=(
                    state.target_revision.candidate.source_revision_id
                ),
                metadata=metadata,
                bind_access_grants=True,
            )
            if normalized_decision in {"reject", "retract"}:
                KnowledgeMaintenanceDecision.objects.using(using).create(
                    organization_id=current_context.organization_id,
                    proposal=proposal,
                    outcome=outcome,
                    actor_id=current_context.actor_id,
                    receipt_ref=str(decision_receipt.id),
                )
    return _maintenance_result_with_receipt(result, decision_receipt)


def _serving_snapshot(context: KnowledgeRequestContext, *, using: str):
    """The organization's serving snapshot, or ``None`` when none is built.

    Same filter and order as ``wiki._require_snapshot``, but an open-loops
    aggregate is not a wiki read: before the first snapshot build the four
    queue sources still serve, so a missing snapshot empties the page source
    instead of 404ing the whole endpoint.
    """

    return (
        KnowledgeGraphSnapshot.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            status=KnowledgeGraphSnapshot.Status.READY,
        )
        .order_by("-snapshot_day", "-built_at", "-id")
        .first()
    )


def _expired_ttl_native_page_items(
    context: KnowledgeRequestContext,
    *,
    now,
    using: str,
) -> list[OpenLoopItem]:
    """Emit fresh_look:review_ttl:{slug} items for accepted BrainPages past review_ttl.

    Not gated on KnowledgeGraphSnapshot or KnowledgeGraphNode. Flags pages referenced
    by an active Playbook revision.
    """
    from datetime import datetime

    from .models import BrainClaim, BrainPage, Playbook, PlaybookSourceBinding

    candidates = list(
        BrainPage.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            status=BrainPage.Status.ACCEPTED,
            review_ttl__isnull=False,
        )
        .annotate(
            accepted_claim_count=Count(
                "claims",
                filter=Q(claims__status=BrainClaim.Status.ACCEPTED),
            )
        )
        .order_by("slug", "id")
    )
    if not candidates:
        return []

    active_playbooks = list(
        Playbook.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            status=Playbook.Status.ACTIVE,
        )
        .values_list("id", "chain")
    )
    active_playbook_ids = [row[0] for row in active_playbooks]
    binding_refs: list[tuple[str, str]] = []
    if active_playbook_ids:
        binding_refs = list(
            PlaybookSourceBinding.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                playbook_id__in=active_playbook_ids,
            )
            .values_list("source_ref", "selector")
        )

    def _is_bound_to_active_playbook(slug: str) -> bool:
        token = slug.lower()
        for src_ref, selector in binding_refs:
            if token in str(src_ref or "").lower() or token in str(selector or "").lower():
                return True
        for _pb_id, chain in active_playbooks:
            if token in str(chain or "").lower():
                return True
        return False

    today = _naive_utc(now).date()
    ttl_items: list[OpenLoopItem] = []
    for page in candidates:
        ttl_days = int(page.review_ttl or 0)
        if ttl_days <= 0:
            continue
        base_date = page.last_verified if page.last_verified is not None else _naive_utc(page.as_of).date()
        expiry_date = base_date + timedelta(days=ttl_days)
        if today <= expiry_date:
            continue
        expiry_dt = datetime(
            expiry_date.year,
            expiry_date.month,
            expiry_date.day,
            tzinfo=dt_timezone.utc,
        )
        bound = _is_bound_to_active_playbook(page.slug)
        title = f"{page.title} (active playbook dependency)" if bound else page.title
        ttl_items.append(
            OpenLoopItem(
                item_ref=f"fresh_look:review_ttl:{page.slug}",
                kind=SOURCE_FRESH_LOOK,
                waiting_since=_iso_utc(expiry_dt),
                waiting_days=_waiting_days(now, expiry_dt),
                title=title,
                detail=FreshLookDetail(
                    claim_count=int(getattr(page, "accepted_claim_count", 0) or 0),
                    active_playbook_bound=bound,
                ),
                link=OpenLoopLink(subject_slug=page.slug),
            )
        )
    return ttl_items


def _fresh_look_items(
    context: KnowledgeRequestContext,
    *,
    now,
    using: str,
    snapshot,
    slug_map: dict[str, str],
) -> tuple[list[OpenLoopItem], bool]:
    """Needs-a-fresh-look items: pages whose readable claims went stale.

    Source 5 applies the wiki's own staleness rule — ``STALE_CLAIM_DAYS``
    against claim ``as_of``, exactly ``wiki._stale_claim_types``' comparison —
    over the caller's granted projections (PR #1988 semantics), never the
    org-wide snapshot. A page is a snapshot entity or concept node with at
    least one readable claim; its age anchors on the page's oldest readable
    claim (the page envelope's ``freshness.oldest_claim_as_of``).
    Also includes expired ``BrainPage.review_ttl`` items from the dedicated
    ``fresh_look:review_ttl:{slug}`` branch regardless of snapshot presence.
    """

    ttl_items = _expired_ttl_native_page_items(context, now=now, using=using)
    if snapshot is None:
        ttl_items.sort(key=lambda item: (item.waiting_since, item.item_ref))
        return _cap(ttl_items)
    node_by_key = {
        node.subject_key: node
        for node in KnowledgeGraphNode.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            snapshot_id=snapshot.id,
        )
        .order_by("node_kind", "subject_key", "id")
    }
    if not node_by_key:
        ttl_items.sort(key=lambda item: (item.waiting_since, item.item_ref))
        return _cap(ttl_items)
    has_entity_nodes = any(
        node.node_kind == KnowledgeGraphNode.NodeKind.ENTITY for node in node_by_key.values()
    )
    concept_claim_types = sorted(
        {
            key[len("claim_type:") :]
            for key, node in node_by_key.items()
            if node.node_kind == KnowledgeGraphNode.NodeKind.CONCEPT
            and key.startswith("claim_type:")
        }
    )
    grants = list(context.access_grants)
    invalidated_current = (
        AcceptedKnowledgeInvalidation.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            revision_id=OuterRef("pk"),
        )
        .order_by()
    )
    current_rev = (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            projection_id=OuterRef("projection_id"),
            id=OuterRef("projection__current_revision_id"),
        )
        .exclude(claim_type__in=tuple(sorted(NON_KNOWLEDGE_CLAIM_TYPES)))
        .filter(~Exists(invalidated_current))
        .order_by()
    )
    invalidated_rev = (
        AcceptedKnowledgeInvalidation.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            revision_id=OuterRef("pk"),
        )
        .order_by()
    )
    revisions = (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            projection__organization_id=context.organization_id,
            projection__status=AcceptedKnowledgeProjection.Status.ACTIVE,
            projection__current_revision_id__isnull=False,
        )
        .filter(
            Q(projection__required_access_grants=[])
            | Q(projection__required_access_grants__contained_by=grants)
        )
        .filter(Exists(current_rev))
        .filter(~Exists(invalidated_rev))
    )
    entity_rows = (
        list(
            revisions.values("projection__object_type", "projection__subject_ref").annotate(
                oldest=Min("as_of"), claims=Count("id")
            )
        )
        if has_entity_nodes
        else []
    )
    concept_rows = (
        list(
            revisions.filter(claim_type__in=concept_claim_types)
            .values("claim_type")
            .annotate(oldest=Min("as_of"), claims=Count("id"))
        )
        if concept_claim_types
        else []
    )
    readable_names: dict[str, str] | None = None
    if entity_rows and _has_hidden_projections(context, using=using):
        _, readable_names = _readable_snapshot_view(context, using=using, snapshot=snapshot)

    # The wiki's own rule, verbatim: a claim observed before now minus
    # STALE_CLAIM_DAYS is stale, compared in naive UTC — anchored on the
    # same page-level ``now`` every other source ages against.
    cutoff = _naive_utc(now) - timedelta(days=STALE_CLAIM_DAYS)

    entity_groups: dict[str, list[Any]] = {}
    for row in entity_rows:
        try:
            key = entity_subject_key(row["projection__object_type"], row["projection__subject_ref"])
        except KnowledgeServiceError:
            # A spelling whose composed key is refused cannot match any
            # snapshot node either, so it belongs to no page: it is absent
            # here for the same reason it is absent from the wiki index.
            continue
        group = entity_groups.setdefault(key, [row["oldest"], 0])
        group[0] = min(group[0], row["oldest"])
        group[1] += row["claims"]

    items: list[OpenLoopItem] = []
    for key, (oldest, claims) in entity_groups.items():
        node = node_by_key.get(key)
        if node is None or node.node_kind != KnowledgeGraphNode.NodeKind.ENTITY:
            continue
        if not _naive_utc(oldest) < cutoff:
            continue
        title = (
            (readable_names or {}).get(key)
            or node.display_name
            or _human_object_type(key.split(":", 2)[1] if key.count(":") >= 2 else "")
        )
        items.append(
            _page_item(
                kind=SOURCE_FRESH_LOOK,
                since=oldest,
                now=now,
                title=str(title),
                detail=FreshLookDetail(claim_count=claims),
                slug=slug_map.get(key) or subject_slug_for(key, str(title)),
            )
        )

    for row in concept_rows:
        key = f"claim_type:{row['claim_type']}"
        node = node_by_key.get(key)
        if node is None or node.node_kind != KnowledgeGraphNode.NodeKind.CONCEPT:
            continue
        if not _naive_utc(row["oldest"]) < cutoff:
            continue
        title = str(node.display_name or row["claim_type"])
        items.append(
            _page_item(
                kind=SOURCE_FRESH_LOOK,
                since=row["oldest"],
                now=now,
                title=title,
                detail=FreshLookDetail(claim_count=row["claims"]),
                slug=slug_map.get(key) or subject_slug_for(key, title),
            )
        )

    items.extend(ttl_items)
    items.sort(key=lambda item: (item.waiting_since, item.item_ref))
    return _cap(items)


def _page_item(
    *,
    kind: str,
    since,
    now,
    title: str,
    detail: FreshLookDetail,
    slug: str,
) -> OpenLoopItem:
    return OpenLoopItem(
        item_ref=f"fresh_look:page:{slug}",
        kind=kind,
        waiting_since=_iso_utc(since),
        waiting_days=_waiting_days(now, since),
        title=title,
        detail=detail,
        link=OpenLoopLink(subject_slug=slug),
    )


# --- page assembly ---------------------------------------------------------

#: The signed-cursor salt for this endpoint, its own namespace like the
#: review and access-grant cursors before it.
_OPEN_LOOPS_CURSOR_SALT = "organization_knowledge.open-loops.v1"


def _open_loops_cursor_offset(
    cursor: str,
    *,
    scope_hash: str,
    set_hash: str,
    count: int,
) -> int:
    """Decode the signed offset cursor, the review endpoints' exact pattern."""

    if not cursor:
        return 0
    try:
        payload = signing.loads(cursor, salt=_OPEN_LOOPS_CURSOR_SALT)
    except signing.BadSignature as exc:
        raise KnowledgeServiceError("invalid open-loops cursor") from exc
    if not isinstance(payload, Mapping) or payload.get("scope_hash") != scope_hash:
        raise KnowledgeServiceError("open-loops cursor does not match this request")
    if payload.get("set_hash") != set_hash:
        raise KnowledgeCursorStale("open-loops set changed; restart from the first page")
    offset = payload.get("offset")
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= count:
        raise KnowledgeServiceError("invalid open-loops cursor")
    return offset


def _open_loops_next_cursor(*, offset: int, scope_hash: str, set_hash: str) -> str:
    return signing.dumps(
        {"version": 1, "offset": offset, "scope_hash": scope_hash, "set_hash": set_hash},
        salt=_OPEN_LOOPS_CURSOR_SALT,
        compress=True,
    )


def _normalize_selected_sources(sources: Collection[str] | None) -> frozenset[str]:
    all_kinds = frozenset(SOURCE_KINDS)
    if sources is None:
        return all_kinds
    if isinstance(sources, (str, bytes)):
        raise ValueError("sources must be a collection of open-loop source kinds")
    selected = frozenset(sources)
    if not selected or not selected.issubset(all_kinds):
        unknown = sorted(selected - all_kinds)
        raise ValueError(
            "sources must be a non-empty subset of supported open-loop kinds"
            + (f" (unknown: {', '.join(unknown)})" if unknown else "")
        )
    return selected


def open_loops_page(
    context: KnowledgeRequestContext,
    *,
    limit: int,
    cursor: str,
    sources: Collection[str] | None = None,
) -> dict[str, Any]:
    """One bounded, receipted open-loops page.

    Gathers the requested capped sources (all five by default), orders the
    merged set oldest-waiting first with a deterministic ``item_ref`` tie-break,
    pages it with a signed offset cursor bound to the caller's scope and the
    page's exact item set, and records exactly one ``open_loops`` receipt
    holding the filtered result (wiki-read replay semantics: same request
    replays the stored result; a different access scope is a conflict, not a
    silent difference).
    """

    _validate_context(context, write=False)
    selected_sources = _normalize_selected_sources(sources)
    is_default_sources = selected_sources == frozenset(SOURCE_KINDS)
    now = timezone.now()
    knowledge_alias = current_tenant_db_alias()
    request_hash = (
        _request_hash("open_loops", limit)
        if is_default_sources
        else _request_hash("open_loops", limit, {"sources": sorted(selected_sources)})
    )
    started = time.monotonic()
    with transaction.atomic(using=knowledge_alias):
        _bind_database_scope(context, using=knowledge_alias)
        need_snapshot = bool({SOURCE_CLEAN_UP, SOURCE_FRESH_LOOK} & selected_sources)
        snapshot = _serving_snapshot(context, using=knowledge_alias) if need_snapshot else None
        slug_map = _subject_slug_map(context, snapshot) if snapshot is not None else {}
        if SOURCE_SUGGESTED_FIX in selected_sources:
            granted_rows = list(
                _granted_projections(context, using=knowledge_alias).values_list(
                    "id", "object_type", "subject_ref", "current_revision_id"
                )
            )
            hidden_correction_subjects = _hidden_correction_subjects(
                context, using=knowledge_alias, granted_rows=granted_rows
            )
        else:
            hidden_correction_subjects = set()
        gathered: dict[str, tuple[list[OpenLoopItem], bool]] = {}
        gathered[SOURCE_INBOX] = (
            _queue_items(
                context,
                now=now,
                corrections_only=False,
                hidden_correction_subjects=hidden_correction_subjects,
            )
            if SOURCE_INBOX in selected_sources
            else ([], False)
        )
        gathered[SOURCE_SUGGESTED_FIX] = (
            _queue_items(
                context,
                now=now,
                corrections_only=True,
                hidden_correction_subjects=hidden_correction_subjects,
            )
            if SOURCE_SUGGESTED_FIX in selected_sources
            else ([], False)
        )
        gathered[SOURCE_MATCHES] = (
            _matches_items(context, now=now)
            if SOURCE_MATCHES in selected_sources
            else ([], False)
        )
        gathered[SOURCE_CLEAN_UP] = (
            _clean_up_items(
                context,
                now=now,
                using=knowledge_alias,
                slug_map=slug_map,
            )
            if SOURCE_CLEAN_UP in selected_sources
            else ([], False)
        )
        gathered[SOURCE_FRESH_LOOK] = (
            _fresh_look_items(
                context,
                now=now,
                using=knowledge_alias,
                snapshot=snapshot,
                slug_map=slug_map,
            )
            if SOURCE_FRESH_LOOK in selected_sources
            else ([], False)
        )

        merged = sorted(
            (item for items, _truncated in gathered.values() for item in items),
            key=lambda item: (item.waiting_since, item.item_ref),
        )
        scope_payload: dict[str, Any] = {
            "organization_id": str(context.organization_id),
            "actor_id": context.actor_id,
            "access_grants": list(context.access_grants),
            "limit": limit,
        }
        if not is_default_sources:
            scope_payload["sources"] = sorted(selected_sources)
        scope_hash = _sha256(scope_payload)
        set_hash = _sha256([[item.item_ref, item.waiting_since] for item in merged])
        offset = _open_loops_cursor_offset(
            cursor,
            scope_hash=scope_hash,
            set_hash=set_hash,
            count=len(merged),
        )
        page_items = merged[offset : offset + limit]
        next_offset = offset + len(page_items)
        has_more = next_offset < len(merged)
        inbox_reflection_count = (
            sum(
                1
                for item in gathered[SOURCE_INBOX][0]
                if isinstance(item.detail, InboxDetail)
                and item.detail.claim_type == "reflection_finding"
            )
            if SOURCE_INBOX in selected_sources
            else None
        )
        source_summaries = tuple(
            OpenLoopSourceSummary(
                kind=kind,
                count=len(gathered[kind][0]),
                truncated=gathered[kind][1],
                reflection_finding_count=(
                    inbox_reflection_count if kind == SOURCE_INBOX else None
                ),
            )
            for kind in SOURCE_KINDS
        )
        result = OpenLoopsPage(
            items=tuple(page_items),
            sources=source_summaries,
            pagination=OpenLoopsPagination(
                count=len(merged),
                returned_count=len(page_items),
                page_size=limit,
                has_more=has_more,
                next_cursor=(
                    _open_loops_next_cursor(
                        offset=next_offset,
                        scope_hash=scope_hash,
                        set_hash=set_hash,
                    )
                    if has_more
                    else ""
                ),
            ),
        ).payload()
        replay = _existing_replay(
            context,
            operation="open_loops",
            request_hash=request_hash,
            bind_access_grants=True,
        )
        if replay is not None:
            return _with_receipt(*replay)
        receipt = _record_result(
            context,
            operation="open_loops",
            request_hash=request_hash,
            result=result,
            started=started,
            object_count=len(result["items"]),
        )
    return _with_receipt(result, receipt)


__all__ = [
    "OPEN_LOOPS_LIMIT_DEFAULT",
    "OPEN_LOOPS_LIMIT_MAX",
    "OPEN_LOOPS_SOURCE_CAP",
    "SOURCE_CLEAN_UP",
    "SOURCE_FRESH_LOOK",
    "SOURCE_INBOX",
    "SOURCE_KINDS",
    "SOURCE_LABELS",
    "SOURCE_MATCHES",
    "SOURCE_SUGGESTED_FIX",
    "CleanUpDetail",
    "FreshLookDetail",
    "InboxDetail",
    "MatchSubject",
    "MatchesDetail",
    "OpenLoopItem",
    "OpenLoopLink",
    "OpenLoopSourceSummary",
    "OpenLoopsPage",
    "OpenLoopsPagination",
    "SuggestedFixDetail",
    "decide_maintenance_proposal",
    "open_loops_page",
    "parse_open_loops_limit",
]
