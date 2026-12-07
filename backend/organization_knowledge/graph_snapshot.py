"""Deterministic nightly builder for the accepted-knowledge graph snapshot.

The snapshot is a derived, rebuildable read model (ADR in
``docs/architecture/components/organization-knowledge.md``): it materializes
accepted-only nodes and edges so the wiki and graph read paths never traverse
the hot append-only knowledge tables on a request. Rows are replaced per run --
build into a ``building`` snapshot, flip to ``ready`` in one transaction that
retires the prior ready snapshot, and never serve a partial build.

A failed build marks its own snapshot ``failed``, deletes that snapshot's
partial rows, raises the repository's deduplicated Command Center alert, and
leaves the previous ready snapshot serving. A successful build resolves the
same alert key, so raise and resolve are one mechanism.
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone as dt_timezone
from typing import Any, Collection, Mapping

from django.db import transaction
from django.db.models import Count, Exists, Max, OuterRef, QuerySet
from django.utils import timezone

from command_center.alert_event_store import (
    alert_error_severity,
    resolve_deduplicated_alert_event,
    upsert_deduplicated_alert_event,
)
from tenancy.connection_manager import current_tenant_db_alias

from .effect_ledger import NON_KNOWLEDGE_CLAIM_TYPES
from .fact_interpretation import interpret_claim_payload
from .lifecycle import _existing_replay, _record_result, _with_receipt
from .playbook import brief_display_name
from .models import (
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRelationship,
    AcceptedKnowledgeRevision,
    Brief,
    KnowledgeGraphEdge,
    KnowledgeGraphNode,
    KnowledgeGraphSnapshot,
    Playbook,
    PlaybookSourceBinding,
)
from .services import (
    KnowledgeRequestContext,
    KnowledgeServiceError,
    _bind_database_scope,
    _parse_observed_at,
    _request_hash,
    _validate_context,
)

#: Default per-organization node ceiling when the org setting is absent.
DEFAULT_NODE_CAP = 5_000

#: Organization setting key that overrides :data:`DEFAULT_NODE_CAP`.
NODE_CAP_SETTING = "knowledge_graph_node_cap"

#: Hard platform ceiling so a mistyped org setting cannot materialize an
#: unbounded read model. An org setting above this is refused loudly.
MAX_NODE_CAP = 50_000

#: One deduplicated Command Center alert per organization per failure mode.
ALERT_DEDUPE_KEY = "organization-knowledge-graph-snapshot"

#: The lifecycle receipt operation this builder records.
BUILD_OPERATION = "build_graph_snapshot"

#: Page ceilings for the bounded read helpers consumed by the wiki API slices.
NODE_PAGE_LIMIT = 200
EDGE_PAGE_LIMIT = 500

#: SQL page ceiling for projection hydration and current-revision payloads.
#: Django buffers iterator results when server-side cursors are disabled, so
#: every projection page needs its own LIMIT, independent of cursor settings.
NAME_RESOLUTION_FETCH_CHUNK = 64

#: Independent ceiling for admitted playbook + motion-brief document nodes so
#: framework sprawl cannot crowd the entity budget. Deterministic slug /
#: brief_ref ordering decides admission; overflow is truncated and counted.
PLAYBOOK_GRAPH_NODE_CAP = 200

#: Payload keys a structured display name may come from. Sentence-shaped keys
#: are deliberately absent: a claim statement is body content, never a title.
_NAME_KEYS = ("name", "title")

#: Payload key naming the record's subject (payload-derived page membership).
#: A page title may come from that identity -- per-field fact records carry no
#: name or title, and the subject their payload names IS their page's name.
_IDENTITY_KEYS = ("subject_id",)

#: Schema-aware composed identity for outcome records (DESIGN (b)).
#:
#: Outcome records carry no name-bearing key: integration/research terminal
#: outcomes hold structured outcome fields plus one claim sentence, and their
#: qualified subject_refs (`integration-outcome:{event.id}` /
#: `research-outcome:{run}:{stage}`) are not name material either -- those are
#: the rows that rendered as the honest "Knowledge" fallback. Their label
#: COMPOSES from the structured fields of the record's schema, through the
#: same token rule `_NAME_KEYS`/`_IDENTITY_KEYS` values pass (`_name_token`),
#: so a UUID (a run id) or a qualified ref can never enter a name, an empty or
#: unmodeled payload still falls through to the fallback, and a claim sentence
#: never qualifies (X-12): `text` is body content (`_claim_statement`), never
#: a title. Every token is a payload value -- no name is invented here.
#:
#: DESIGN (a) follow-on, deliberately not implemented here: publishers may
#: attach name-bearing keys (`name`/`title`) in
#: `backend/integrations/knowledge_registry.py` and
#: `backend/research_tables/knowledge_publication.py` for richer
#: source-supplied names. `_NAME_KEYS` already wins over this composition, so
#: those names take over automatically when they land.
_OUTCOME_NAME_PART_KEYS: Mapping[str, tuple[str, ...]] = {
    "integration_terminal_outcome.v1": ("provider_key", "operation", "status"),
    "research_stage_outcome.v1": ("stage_key", "run_id", "status"),
}

#: Payload keys whose text form names the subject a claim record belongs to.
_SUBJECT_TYPE_KEY = "subject_type"
_SUBJECT_ID_KEY = "subject_id"

#: Payload keys a claim statement may come from, most specific first.
_SENTENCE_KEYS = ("text", "summary", "statement", "value")

#: The business concepts the wiki's Concepts group may read: one product topic
#: name per claim type. This vocabulary IS the concept population — a claim
#: type joins the Concepts group exactly when this map names its topic, so the
#: sidebar can never read internal claim-type taxonomy (KG-4). A claim type
#: with no curated topic is not a business concept: its claims stay on their
#: subject's entity page and it never becomes a concept node (see
#: ``_admission_plan``). Registering a new claim type means naming its
#: business topic here, or it stays off the Concepts list.
_CLAIM_TYPE_TOPIC_NAMES: Mapping[str, str] = {
    # Account vocabulary (legacy accepted claim types).
    "account_health": "Account health",
    "account_note": "Account notes",
    "account_state": "Account status",
    "competitor_profile": "Competitor profiles",
    "objection_handling": "Objection handling",
    "private_notes": "Private notes",
    # Research (brain_training): the facts and verdicts research publishes.
    "research_context_fact": "Company facts",
    "research_eligibility_verdict": "Eligibility verdicts",
    "research_stage_outcome": "Research outcomes",
    # Conversation memory (brain_training interactions).
    "commitment_made": "Commitments",
    "decision_rationale": "Decision rationale",
    "escalation_reason": "Escalations",
    "next_step_stated": "Next steps",
    "objection_raised": "Objections raised",
    # Reflection over the organization's own knowledge.
    "reflection_finding": "Reflection finding",
    # Quote-to-cash state records.
    "qtc_billing_state": "Billing status",
    "qtc_customer_identity": "Customer identity",
    "qtc_order_state": "Order status",
    "qtc_provisioning_state": "Provisioning status",
    "qtc_reconciliation_state": "Reconciliation status",
    # Integration runs.
    "integration_terminal_outcome": "Integration outcomes",
}

#: Redundant identity prefix on a legacy subject_ref (`entity:<type>:` …).
_ENTITY_REF_PREFIX = re.compile(r"^entity:[^:]+:")

#: A composed entity subject key never repeats its own `entity:` prefix.
_DOUBLED_ENTITY_KEY = re.compile(r"entity:[^:]*:entity:")

#: Longest claim statement the wiki read model carries in prose.
CLAIM_STATEMENT_LIMIT = 500


@dataclass(frozen=True, slots=True)
class _AdmissionPlan:
    concepts: tuple[dict[str, Any], ...]
    entities: tuple[dict[str, Any], ...]
    clusters: tuple[dict[str, Any], ...]
    playbooks: tuple[dict[str, Any], ...]
    motion_briefs: tuple[dict[str, Any], ...]
    node_cap: int
    stats: dict[str, Any]


def _humanize(value: str) -> str:
    text = str(value or "").replace("_", " ").replace("-", " ").strip()
    return text[:1].upper() + text[1:] if text else "Knowledge"


def business_concept_topic(claim_type: Any) -> str | None:
    """The business topic one claim type's concept page reads as, or ``None``.

    ``None`` means "not a business concept": no concept node and no Concepts
    entry for that claim type. This predicate is the Concepts boundary every
    consumer shares — the snapshot admission plan filters through it and
    :func:`claim_type_topic_name` names through it.
    """
    return _CLAIM_TYPE_TOPIC_NAMES.get(str(claim_type or "").strip())


def claim_type_topic_name(claim_type: Any) -> str:
    """A concept page's real topic name — never a raw or humanized field key.

    An unnamed claim type is not a business concept and has no topic: it reads
    as plain ``Knowledge`` here, and it never becomes a concept node at all
    (``_admission_plan`` admits concepts through :func:`business_concept_topic`),
    so internal claim-type taxonomy can never surface as a page title or in
    the Wiki sidebar's Concepts group.
    """
    return business_concept_topic(claim_type) or "Knowledge"


def normalize_entity_subject_ref(subject_ref: Any) -> str:
    """The leaf identifier of an entity subject_ref, composed-once safe.

    Legacy rows store a subject_ref that already carries its own
    `entity:<type>:` prefix; every redundant prefix strips away so the leaf
    composes into exactly one subject key.
    """
    ref = str(subject_ref or "").strip()
    previous = None
    while ref != previous:
        previous = ref
        ref = _ENTITY_REF_PREFIX.sub("", ref)
    return ref


def entity_subject_key(object_type: Any, subject_ref: Any) -> str:
    """Compose `entity:<object_type>:<subject_ref>` exactly once.

    A composed key that still repeats its own prefix raises loudly: a
    corrupted identity must never serialize into a snapshot or a page.
    """
    object_type = str(object_type or "").strip()
    ref = normalize_entity_subject_ref(subject_ref)
    if not object_type or not ref:
        raise KnowledgeServiceError(
            "entity subject keys need an object type and a leaf subject ref"
        )
    key = f"entity:{object_type}:{ref}"
    if _DOUBLED_ENTITY_KEY.search(key) or "entity:" in ref:
        raise KnowledgeServiceError(
            f"refused doubled entity subject key {key!r}; subject_ref must be "
            "the leaf identifier"
        )
    return key


def entity_subject_ref_spellings(
    object_type: Any, subject_ref: Any
) -> tuple[str, ...]:
    """Every stored spelling of one entity subject_ref (legacy prefixed rows)."""
    object_type = str(object_type or "").strip()
    ref = normalize_entity_subject_ref(subject_ref)
    spellings = {ref}
    if object_type:
        spellings.add(f"entity:{object_type}:{ref}")
    spellings.add(f"entity:{ref}")
    return tuple(sorted(spellings))


def payload_subject_identity(payload: Any) -> tuple[str, str] | None:
    """The subject one claim record's payload names, or ``None``.

    A per-field fact record (``research_accepted_fact.v1``) names its subject
    in the payload (``subject_type``/``subject_id`` strings, e.g. ``company`` /
    ``mhnproperties.com``). Both keys must be present as non-empty strings --
    whitespace is insignificant -- or the payload names no subject and the
    record keeps its declared ``(object_type, subject_ref)`` identity.
    """
    if not isinstance(payload, Mapping):
        return None
    subject_type = payload.get(_SUBJECT_TYPE_KEY)
    subject_id = payload.get(_SUBJECT_ID_KEY)
    if not isinstance(subject_type, str) or not isinstance(subject_id, str):
        return None
    object_type = subject_type.strip()
    subject_ref = subject_id.strip()
    if not object_type or not subject_ref:
        return None
    return object_type, subject_ref


def projection_page_identity(
    object_type: Any, subject_ref: Any, payload: Any
) -> tuple[str, str]:
    """The page identity one accepted claim record is a member of.

    Payload-derived page membership: when the record's payload names its
    subject, the record is one member claim of that subject's page (a
    per-field ``research-company-fact`` record renders under the company its
    payload names, never as a company entity page of its own); otherwise the
    page identity is the declared ``(object_type, subject_ref)`` pair. Every
    read surface -- snapshot nodes, wiki pages, article ``[[link]]``
    resolution, Brain exports and relationship links -- derives the same
    identity from this one rule.
    """
    named = payload_subject_identity(payload)
    if named is not None:
        return named
    return str(object_type or "").strip(), normalize_entity_subject_ref(subject_ref)


@dataclass(frozen=True, slots=True)
class _PageIdentityRow:
    projection_id: uuid.UUID
    identity: tuple[str, str]
    revision_id: uuid.UUID | None
    payload: Any
    created_at: datetime | None


def _page_identity_rows(
    context: KnowledgeRequestContext,
    *,
    using: str,
    projections: QuerySet[AcceptedKnowledgeProjection],
):
    """Chunked payload-derived page identity, one row per projection.

    Current-revision payloads are fetched per bounded chunk
    (``NAME_RESOLUTION_FETCH_CHUNK``) so membership derivation never collects
    an unbounded claim-sized set.
    """
    last_id: uuid.UUID | None = None
    while True:
        page_query = projections.order_by("id")
        if last_id is not None:
            page_query = page_query.filter(id__gt=last_id)
        page = list(
            page_query.values_list(
                "id", "object_type", "subject_ref", "current_revision_id"
            )[:NAME_RESOLUTION_FETCH_CHUNK]
        )
        if not page:
            return
        payloads = {
            revision_id: (payload, created_at)
            for revision_id, payload, created_at in AcceptedKnowledgeRevision.objects.using(
                using
            )
            .filter(
                organization_id=context.organization_id,
                id__in={row[3] for row in page if row[3] is not None},
            )
            .values_list("id", "payload", "created_at")
        }
        for projection_id, object_type, subject_ref, revision_id in page:
            payload, created_at = payloads.get(revision_id, (None, None))
            yield _PageIdentityRow(
                projection_id=projection_id,
                identity=projection_page_identity(object_type, subject_ref, payload),
                revision_id=revision_id,
                payload=payload,
                created_at=created_at,
            )
        last_id = page[-1][0]
        if len(page) < NAME_RESOLUTION_FETCH_CHUNK:
            return


UUID_LIKE_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


def _humanize_name(value: Any) -> str:
    """A short display name from an identifier slug: `acme-industrial` → `Acme Industrial`."""
    raw = normalize_entity_subject_ref(value).strip()
    if not raw or UUID_LIKE_RE.fullmatch(raw):
        return ""
    text = raw.replace("_", " ").replace("-", " ").strip()
    if not text or ":" in text:
        return ""
    return text.title()[:255]


def _name_token(value: Any) -> str:
    """One payload value admitted as name material, else ``""``.

    The single acceptance rule every payload-derived name goes through: a
    non-empty scalar that is neither a UUID nor a qualified ref (those
    identify, they do not name). Sentence-shaped keys never reach here
    (X-12); callers pass name/identity/composition keys only.
    """
    if not isinstance(value, (str, int, float)):
        return ""
    text = str(value).strip()
    if not text or UUID_LIKE_RE.fullmatch(text) or ":" in text:
        return ""
    return text


def _composed_outcome_identity(payload: Mapping[str, Any]) -> str:
    """An outcome record's name composed from its schema's fields, or ``""``.

    Extends the payload-derived identity chain (_IDENTITY_KEYS) with the one
    shape that has no single identity key: an outcome record is named by the
    structured outcome fields its schema declares (_OUTCOME_NAME_PART_KEYS).
    """
    part_keys = _OUTCOME_NAME_PART_KEYS.get(
        str(payload.get("schema_version") or "").strip()
    )
    if not part_keys:
        return ""
    parts = [token for key in part_keys if (token := _name_token(payload.get(key)))]
    return _humanize(" ".join(parts)) if parts else ""


def _display_name(payload: Any, fallback: str, *, empty: str = "Knowledge") -> str:
    """A page title: the structured name, else the identity the payload names.

    Sentence-shaped payload fields (`text`, `summary`, …) never qualify — those
    are claim statements for the page body (`_claim_statement`), and a claim
    sentence must not become a page title.
    """
    if isinstance(payload, Mapping):
        for key in _NAME_KEYS:
            text = _name_token(payload.get(key))
            if text:
                return text[:255]
        for key in _IDENTITY_KEYS:
            text = _name_token(payload.get(key))
            if text:
                return text[:255]
        composed = _composed_outcome_identity(payload)
        if composed:
            return composed[:255]
    name = _humanize_name(fallback)
    return name or empty


def entity_fallback_name(object_type: Any, subject_ref: Any) -> str:
    """The title of an entity no record names: the identifier's own name, else
    an explicit "Unnamed <type>" label -- never the generic word "Knowledge",
    which reads as the wiki root and hides that the subject has no name."""
    name = _humanize_name(subject_ref)
    if name:
        return name
    kind = str(object_type or "").replace("_", " ").replace("-", " ").strip().lower()
    return f"Unnamed {kind}" if kind else "Unnamed entity"


def _claim_statement(payload: Any, fallback: str = "") -> str:
    """A claim rendered as its statement sentence, never a bare field dump.

    A registered fact family (a Research per-field fact) carries no ``text``:
    its typed interpretation renders the predicate, value, unit and pinned
    definition, so the company's own display value is never shown as if it
    were the assertion. Other families keep their verbatim sentence keys.
    """

    if isinstance(payload, Mapping):
        interpretation = interpret_claim_payload(payload)
        if interpretation is not None:
            return str(interpretation["statement"])[:CLAIM_STATEMENT_LIMIT]
        for key in _SENTENCE_KEYS:
            value = payload.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value).strip()[:CLAIM_STATEMENT_LIMIT]
        for key in _NAME_KEYS:
            value = payload.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value).strip()[:CLAIM_STATEMENT_LIMIT]
    return _humanize_name(fallback)


def _node_cap_for_organization(context: KnowledgeRequestContext, *, using: str) -> int:
    from users.models import Organization

    row = (
        Organization.objects.using(using)
        .filter(id=context.organization_id)
        .values_list("settings", flat=True)
        .first()
    )
    raw = (row or {}).get(NODE_CAP_SETTING)
    if raw is None:
        return DEFAULT_NODE_CAP
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise KnowledgeServiceError(
            f"organization setting {NODE_CAP_SETTING!r} must be an integer"
        )
    if not 1 <= raw <= MAX_NODE_CAP:
        raise KnowledgeServiceError(
            f"organization setting {NODE_CAP_SETTING!r} must be between 1 and "
            f"{MAX_NODE_CAP}"
        )
    return raw


def _eligible_projections(
    context: KnowledgeRequestContext,
    *,
    using: str,
    active_only: bool = True,
):
    """Projections whose current revision is accepted and not invalidated.

    ``active_only`` keeps the admission authority's normal shape -- active projections
    only. A bounded read that must also show retracted or invalidated identities (an
    audit surface) passes ``False`` and still gets only projections carrying a visible,
    non-invalidated current revision.

    The relationship leg of ">=1 accepted claim or relationship" is subsumed:
    ``AcceptedKnowledgeRelationship`` endpoints are only usable when both
    projections carry a visible current revision, so a projection with a
    relationship always carries a claim.

    Non-knowledge claim types (Ruling 2: governed actions; Ruling 3:
    operational outcomes) are excluded here so they can never become entity
    nodes or edge endpoints: an excluded projection also leaves ``_edge_groups`` and its
    ``action_informed_by_claim`` relationships drop with it.
    """

    invalidated_current = (
        AcceptedKnowledgeInvalidation.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            revision_id=OuterRef("pk"),
        )
        .order_by()
    )
    current_revision = (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            projection_id=OuterRef("pk"),
            id=OuterRef("current_revision_id"),
        )
        .exclude(claim_type__in=tuple(sorted(NON_KNOWLEDGE_CLAIM_TYPES)))
        .filter(~Exists(invalidated_current))
        .order_by()
    )
    queryset = (
        AcceptedKnowledgeProjection.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            current_revision_id__isnull=False,
        )
        .filter(Exists(current_revision))
    )
    if active_only:
        queryset = queryset.filter(status=AcceptedKnowledgeProjection.Status.ACTIVE)
    return queryset


@dataclass(frozen=True)
class _EntityReadView:
    counts: dict[str, int]
    names: dict[str, str]
    overflow_counts: dict[str, int]


class _DerivedPageKeys(Mapping[tuple[str, str], str]):
    """Subject keys composed lazily per scanned page identity.

    The node budget must rank every identity BEFORE keys are known, so this
    mapping lets one bounded scan count and name all of them: each key is
    composed on first use (bounded memory, one entry per identity) and a
    corrupted identity raises exactly as node composition does -- a corrupted
    identity must never serialize into a snapshot or a page. Always truthy
    (``__bool__``): a lazy map is open for business even before any row has
    populated it, unlike a finished dict of admitted keys.
    """

    def __init__(self) -> None:
        self._keys: dict[tuple[str, str], str] = {}

    def __getitem__(self, identity: tuple[str, str]) -> str:
        try:
            return self._keys[identity]
        except KeyError:
            key = entity_subject_key(*identity)
            self._keys[identity] = key
            return key

    def __iter__(self):
        return iter(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def __bool__(self) -> bool:
        return True

    @property
    def identities(self) -> dict[tuple[str, str], str]:
        """Every identity seen so far, mapped to its composed subject key."""
        return dict(self._keys)


def _entity_read_view(
    context: KnowledgeRequestContext,
    *,
    using: str,
    projections: QuerySet[AcceptedKnowledgeProjection],
    entity_keys: Mapping[tuple[str, str], str],
    cluster_types: Collection[str] = (),
) -> _EntityReadView:
    """Count and name exactly the same current page-membership candidates.

    The caller supplies eligible (builder) or granted (wiki) projections and
    admitted nodes, keyed by payload-derived page identity
    (``projection_page_identity``): several per-field records that name one
    subject count as one page's members. Scan immutable projection IDs, not
    mutable ranks or offsets, under the caller's existing transaction. Each
    SQL result has at most 64 rows even with DISABLE_SERVER_SIDE_CURSORS.
    Only admitted-node counts and name winners plus cluster counts survive a
    page; no claim-sized collection or IN list is retained. Page membership is
    the same derivation node composition applies, so counts and names can
    never disagree with the node keys.
    """
    counts: dict[str, int] = {}
    names: dict[str, str] = {}
    markers: dict[str, tuple[datetime, uuid.UUID]] = {}
    overflow_counts = dict.fromkeys(cluster_types, 0)
    if not entity_keys and not overflow_counts:
        return _EntityReadView(counts, names, overflow_counts)
    for row in _page_identity_rows(context, using=using, projections=projections):
        key = entity_keys.get(row.identity)
        if key is None:
            if row.identity[0] in overflow_counts:
                overflow_counts[row.identity[0]] += 1
            continue
        counts[key] = counts.get(key, 0) + 1
        name = _display_name(row.payload, "", empty="")
        if not name or row.created_at is None or row.revision_id is None:
            continue
        marker = (row.created_at, row.revision_id)
        if key not in markers or marker > markers[key]:
            markers[key] = marker
            names[key] = name
    return _EntityReadView(counts, names, overflow_counts)


def _admission_plan(
    context: KnowledgeRequestContext,
    *,
    using: str,
    node_cap: int,
) -> _AdmissionPlan:
    """Derive the bounded node/edge population for one snapshot build."""

    eligible = _eligible_projections(context, using=using)
    claim_type_rows = list(
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            id__in=eligible.values("current_revision_id"),
        )
        .exclude(claim_type__in=sorted(NON_KNOWLEDGE_CLAIM_TYPES))
        .values("claim_type")
        .annotate(claim_count=Count("id"))
        .order_by("claim_type")
    )
    # Concepts are business concepts only (KG-4): a claim type joins the
    # Concepts group exactly when the product vocabulary names its topic. Any
    # other claim type keeps its claims on their subject's entity page and
    # never becomes a concept node, so internal claim-type taxonomy can never
    # read as a business concept in the wiki.
    claim_type_rows = [
        row
        for row in claim_type_rows
        if business_concept_topic(row["claim_type"]) is not None
    ]
    concept_count = len(claim_type_rows)
    # ONE bounded scan through the shared reader: page membership, claim
    # counts and the newest name-bearing label per identity all derive from
    # the same rows (payloads fetched in NAME_RESOLUTION_FETCH_CHUNK pages),
    # so the node budget ranks canonical pages without a second payload pass.
    page_keys = _DerivedPageKeys()
    identity_view = _entity_read_view(
        context,
        using=using,
        projections=eligible,
        entity_keys=page_keys,
        cluster_types=(),
    )
    projection_count = sum(identity_view.counts.values())
    identity_counts = {
        identity: identity_view.counts[key]
        for identity, key in page_keys.identities.items()
    }
    type_counts: dict[str, int] = {}
    for identity, count in identity_counts.items():
        type_counts[identity[0]] = type_counts.get(identity[0], 0) + count
    entity_group_count = len(identity_counts)
    type_count = len(type_counts)

    overhead = concept_count + type_count
    if node_cap < overhead:
        raise KnowledgeServiceError(
            f"organization setting {NODE_CAP_SETTING!r} ({node_cap}) is below the "
            f"{overhead} concept and object-type cluster nodes this organization's "
            "accepted knowledge requires"
        )
    entity_budget = max(node_cap - overhead, 0)
    # Rank canonical page identities (payload-derived membership): a page
    # whose members are many per-field records outranks a lone record, so the
    # node budget buys real subjects rather than one-claim fact pages.
    ordered_groups = sorted(
        identity_counts.items(),
        key=lambda item: (
            item[0][0] not in {"brain_page", "brain_claim"},
            -item[1],
            item[0][0],
            item[0][1],
        ),
    )
    kept_groups = dict(ordered_groups[:entity_budget])
    folded = len(ordered_groups) > entity_budget

    overflow_counts: dict[str, int] = {}
    if folded:
        for identity, count in identity_counts.items():
            if identity not in kept_groups:
                overflow_counts[identity[0]] = overflow_counts.get(identity[0], 0) + count

    clusters = [
        {
            "subject_key": f"object_type:{object_type}",
            "display_name": _humanize(object_type),
            "cluster": object_type,
            "claim_count": remaining,
        }
        for object_type, remaining in sorted(overflow_counts.items())
        if remaining > 0
    ]

    concepts = tuple(
        {
            "subject_key": f"claim_type:{row['claim_type']}",
            "display_name": claim_type_topic_name(row["claim_type"]),
            "cluster": row["claim_type"],
            "claim_count": row["claim_count"],
        }
        for row in claim_type_rows
    )
    # One entity node per composed subject key: every record whose payload
    # names a subject contributes one member claim to that subject's page, and
    # legacy rows that store a prefixed subject_ref collapse onto the same
    # leaf identity instead of double-prefixing it.
    entities_by_key: dict[str, dict[str, Any]] = {}
    for identity in sorted(kept_groups):
        subject_key = page_keys[identity]
        existing = entities_by_key.get(subject_key)
        if existing is None:
            entities_by_key[subject_key] = {
                "subject_key": subject_key,
                "display_name": identity_view.names.get(subject_key)
                or entity_fallback_name(identity[0], identity[1]),
                "cluster": identity[0],
                "claim_count": identity_view.counts[subject_key],
                "object_type": identity[0],
                "subject_ref": identity[1],
            }
    entities = tuple(entities_by_key[key] for key in sorted(entities_by_key))
    playbooks, motion_briefs, playbook_stats = _admit_playbook_documents(
        context, using=using
    )
    stats = {
        "node_cap": node_cap,
        "overflow": folded,
        "concept_node_count": concept_count,
        "entity_node_count": len(entities),
        "cluster_node_count": len(clusters),
        "eligible_projection_count": projection_count,
        "eligible_entity_group_count": entity_group_count,
        "object_type_count": type_count,
        "claim_type_count": concept_count,
    }
    stats.update(playbook_stats)
    return _AdmissionPlan(
        concepts=concepts,
        entities=entities,
        clusters=tuple(clusters),
        playbooks=playbooks,
        motion_briefs=motion_briefs,
        node_cap=node_cap,
        stats=stats,
    )


def _admit_playbook_documents(
    context: KnowledgeRequestContext,
    *,
    using: str,
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...], dict[str, Any]]:
    """Accepted-only playbook and motion-brief document nodes.

    A playbook document is admitted when its LATEST revision is ``active``
    (drafts and retired documents stay out -- the 2.1 accepted-only rule
    applied to governed documents). A motion brief is admitted when it is the
    latest revision of its document, carries at least one recorded approval,
    and its pinned playbook document is admitted.
    """

    grouped = list(
        Playbook.objects.using(using)
        .filter(organization_id=context.organization_id)
        .values("slug")
        .annotate(revision_count=Count("id"), max_revision=Max("revision"))
        .order_by("slug")[: PLAYBOOK_GRAPH_NODE_CAP + 1]
    )
    truncated = len(grouped) > PLAYBOOK_GRAPH_NODE_CAP
    grouped = grouped[:PLAYBOOK_GRAPH_NODE_CAP]
    pairs = {(row["slug"], row["max_revision"]) for row in grouped}
    currents = [
        row
        for row in Playbook.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            slug__in=[row["slug"] for row in grouped],
            revision__in=[row["max_revision"] for row in grouped],
        )
        if (row.slug, row.revision) in pairs
    ]
    revision_counts = {row["slug"]: row["revision_count"] for row in grouped}
    playbooks: list[dict[str, Any]] = []
    admitted_slugs: set[str] = set()
    for row in sorted(currents, key=lambda item: item.slug):
        if row.status != Playbook.Status.ACTIVE:
            continue
        admitted_slugs.add(row.slug)
        playbooks.append(
            {
                "subject_key": f"playbook:{row.slug}",
                "display_name": row.title,
                "cluster": row.motion_type,
                "claim_count": revision_counts.get(row.slug, 1),
                "slug": row.slug,
                "playbook_row_id": row.id,
            }
        )
    motion_briefs: list[dict[str, Any]] = []
    if admitted_slugs:
        brief_grouped = list(
            Brief.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                playbook__slug__in=admitted_slugs,
            )
            .values("brief_ref")
            .annotate(revision_count=Count("id"), max_revision=Max("revision"))
            .order_by("brief_ref")[: PLAYBOOK_GRAPH_NODE_CAP + 1]
        )
        brief_truncated = len(brief_grouped) > PLAYBOOK_GRAPH_NODE_CAP
        brief_grouped = brief_grouped[:PLAYBOOK_GRAPH_NODE_CAP]
        brief_pairs = {
            (row["brief_ref"], row["max_revision"]) for row in brief_grouped
        }
        briefs = [
            row
            for row in Brief.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                brief_ref__in=[row["brief_ref"] for row in brief_grouped],
                revision__in=[row["max_revision"] for row in brief_grouped],
            )
            .select_related("playbook")
            if (row.brief_ref, row.revision) in brief_pairs
        ]
        for brief in sorted(briefs, key=lambda item: str(item.brief_ref)):
            if not brief.approvals:
                continue
            motion_briefs.append(
                {
                    "subject_key": f"motion_brief:{brief.brief_ref}",
                    "display_name": brief_display_name(brief),
                    "cluster": "motion_brief",
                    "claim_count": 1,
                    "brief_ref": brief.brief_ref,
                    "playbook_slug": brief.playbook.slug,
                }
            )
        truncated = truncated or brief_truncated
    return tuple(playbooks), tuple(motion_briefs), {
        "playbook_node_count": len(playbooks),
        "motion_brief_node_count": len(motion_briefs),
        "playbook_nodes_truncated": truncated,
    }


@dataclass
class _EdgeAggregate:
    weight: int = 0
    evidence_revision_ref: uuid.UUID | None = None
    evidence_key: tuple[datetime, str] | None = None


def _edge_groups(
    context: KnowledgeRequestContext,
    *,
    using: str,
    plan: _AdmissionPlan,
    eligible,
) -> tuple[list[dict[str, Any]], int]:
    """Aggregate accepted relationships onto admitted node keys."""

    invalidated_revision_ids = AcceptedKnowledgeInvalidation.objects.using(
        using
    ).filter(organization_id=context.organization_id).values("revision_id")
    relationship_rows = list(
        AcceptedKnowledgeRelationship.objects.using(using)
        .filter(
            organization_id=context.organization_id,
            source_projection__in=eligible,
            target_projection__in=eligible,
        )
        .exclude(evidence_revision_id__in=invalidated_revision_ids)
        .values_list(
            "source_projection_id",
            "target_projection_id",
            "relationship_type",
            "evidence_revision_id",
            "evidence_revision__as_of",
        )
    )
    if not relationship_rows:
        return [], 0

    referenced_ids = {
        projection_id
        for row in relationship_rows
        for projection_id in (row[0], row[1])
    }
    keys_by_projection = {
        row.projection_id: row.identity
        for row in _page_identity_rows(
            context,
            using=using,
            projections=eligible.filter(id__in=referenced_ids),
        )
    }
    missing = sorted(str(value) for value in referenced_ids - set(keys_by_projection))
    if missing:
        raise KnowledgeServiceError(
            "graph snapshot relationship endpoints lost their admission: "
            + ", ".join(missing[:5])
        )
    kept_keys = {entity["subject_key"] for entity in plan.entities}

    def node_key(projection_id: uuid.UUID) -> str:
        identity = keys_by_projection[projection_id]
        subject_key = entity_subject_key(*identity)
        if subject_key in kept_keys:
            return subject_key
        return f"object_type:{identity[0]}"

    aggregates: dict[tuple[str, str, str], _EdgeAggregate] = {}
    self_edges_skipped = 0
    for (
        source_id,
        target_id,
        relationship_type,
        evidence_revision_id,
        evidence_as_of,
    ) in relationship_rows:
        source_key = node_key(source_id)
        target_key = node_key(target_id)
        if source_key == target_key:
            self_edges_skipped += 1
            continue
        group = aggregates.setdefault(
            (source_key, target_key, relationship_type), _EdgeAggregate()
        )
        group.weight += 1
        if evidence_revision_id is not None and evidence_as_of is not None:
            candidate = (evidence_as_of, str(evidence_revision_id))
            if group.evidence_key is None or candidate > group.evidence_key:
                group.evidence_key = candidate
                group.evidence_revision_ref = evidence_revision_id
    groups = [
        {
            "source_key": source_key,
            "target_key": target_key,
            "relationship_type": relationship_type,
            "weight": aggregate.weight,
            "evidence_revision_ref": aggregate.evidence_revision_ref,
        }
        for (source_key, target_key, relationship_type), aggregate in sorted(
            aggregates.items()
        )
    ]
    return groups, self_edges_skipped


def _playbook_edge_groups(
    context: KnowledgeRequestContext,
    *,
    using: str,
    plan: _AdmissionPlan,
) -> list[dict[str, Any]]:
    """``binds_source`` and ``used_by_brief`` edges over admitted documents.

    A binding resolves to an ADMITTED node only (the declared source's entity
    node, its overflow cluster, or an admitted document node) -- an unadmitted
    target yields no edge rather than a guess.
    """

    admitted: set[str] = set()
    for rows in (
        plan.concepts,
        plan.entities,
        plan.clusters,
        plan.playbooks,
        plan.motion_briefs,
    ):
        admitted.update(row["subject_key"] for row in rows)

    def resolve_target(source_ref: str) -> tuple[str | None, uuid.UUID | None]:
        ref = str(source_ref or "").strip()
        if not ref:
            return None, None
        if ref in admitted:
            return ref, None
        if ref.startswith("entity:"):
            object_type, _, subject_ref = ref[len("entity:") :].partition(":")
            projection = (
                AcceptedKnowledgeProjection.objects.using(using)
                .filter(
                    organization_id=context.organization_id,
                    object_type=object_type,
                    subject_ref__in=entity_subject_ref_spellings(
                        object_type, subject_ref
                    ),
                    status=AcceptedKnowledgeProjection.Status.ACTIVE,
                    current_revision_id__isnull=False,
                )
                .order_by("-id")
                .first()
            )
            evidence = projection.current_revision_id if projection else None
            entity_key = entity_subject_key(object_type, subject_ref)
            if entity_key in admitted:
                return entity_key, evidence
            cluster_key = f"object_type:{object_type}"
            if cluster_key in admitted:
                return cluster_key, evidence
            return None, evidence
        try:
            revision_id = uuid.UUID(ref)
        except ValueError:
            return None, None
        revision = (
            AcceptedKnowledgeRevision.objects.using(using)
            .filter(organization_id=context.organization_id, id=revision_id)
            .first()
        )
        if revision is None:
            return None, None
        projection = (
            AcceptedKnowledgeProjection.objects.using(using)
            .filter(
                organization_id=context.organization_id, id=revision.projection_id
            )
            .first()
        )
        if projection is None:
            return None, revision_id
        entity_key = entity_subject_key(
            projection.object_type, projection.subject_ref
        )
        if entity_key in admitted:
            return entity_key, revision_id
        cluster_key = f"object_type:{projection.object_type}"
        if cluster_key in admitted:
            return cluster_key, revision_id
        return None, revision_id

    aggregates: dict[tuple[str, str, str], _EdgeAggregate] = {}
    for playbook in plan.playbooks:
        bindings = (
            PlaybookSourceBinding.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                playbook_id=playbook["playbook_row_id"],
            )
            .order_by("slot_key", "id")
        )
        for binding in bindings:
            target_key, evidence_revision_ref = resolve_target(binding.source_ref)
            if target_key is None or target_key == playbook["subject_key"]:
                continue
            group = aggregates.setdefault(
                (playbook["subject_key"], target_key, "binds_source"),
                _EdgeAggregate(),
            )
            group.weight += 1
            if evidence_revision_ref is not None and group.evidence_revision_ref is None:
                group.evidence_revision_ref = evidence_revision_ref
    for brief in plan.motion_briefs:
        source_key = f"playbook:{brief['playbook_slug']}"
        if source_key not in admitted:
            continue
        group = aggregates.setdefault(
            (source_key, brief["subject_key"], "used_by_brief"),
            _EdgeAggregate(),
        )
        group.weight += 1
    return [
        {
            "source_key": source_key,
            "target_key": target_key,
            "relationship_type": relationship_type,
            "weight": aggregate.weight,
            "evidence_revision_ref": aggregate.evidence_revision_ref,
        }
        for (source_key, target_key, relationship_type), aggregate in sorted(
            aggregates.items()
        )
    ]


def _materialize(
    context: KnowledgeRequestContext,
    *,
    snapshot_id: uuid.UUID,
    plan: _AdmissionPlan,
    using: str,
) -> dict[str, Any]:
    """Write one snapshot's nodes and aggregated edges in one transaction."""

    node_rows = [
        {
            "subject_key": row["subject_key"],
            "display_name": row["display_name"],
            "cluster": row["cluster"],
            "claim_count": row["claim_count"],
            "layout_hints": {
                "cluster_key": row["cluster"],
                "rank": row["claim_count"],
                "aggregate": kind == "cluster",
            },
            "node_kind": {
                "concept": KnowledgeGraphNode.NodeKind.CONCEPT,
                "cluster": KnowledgeGraphNode.NodeKind.CONCEPT,
                "entity": KnowledgeGraphNode.NodeKind.ENTITY,
                "playbook": KnowledgeGraphNode.NodeKind.PLAYBOOK,
                "motion_brief": KnowledgeGraphNode.NodeKind.MOTION_BRIEF,
            }[kind],
            "snapshot_id": snapshot_id,
        }
        for kind, rows in (
            ("concept", plan.concepts),
            ("entity", plan.entities),
            ("cluster", plan.clusters),
            ("playbook", plan.playbooks),
            ("motion_brief", plan.motion_briefs),
        )
        for row in rows
    ]
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        # The edge reads hit RLS-guarded knowledge tables, so they run inside
        # the bound transaction: unbound under a role without BYPASSRLS they
        # return no rows and the snapshot would materialize edgeless.
        edge_groups, self_edges_skipped = _edge_groups(
            context,
            using=using,
            plan=plan,
            eligible=_eligible_projections(context, using=using),
        )
        edge_groups = edge_groups + _playbook_edge_groups(
            context, using=using, plan=plan
        )
        node_ids = {
            row["subject_key"]: uuid.uuid4() for row in node_rows
        }
        KnowledgeGraphNode.objects.using(using).bulk_create(
            [
                KnowledgeGraphNode(
                    id=node_ids[row["subject_key"]],
                    organization_id=context.organization_id,
                    **row,
                )
                for row in node_rows
            ],
            batch_size=500,
        )
        edge_rows = [
            KnowledgeGraphEdge(
                organization_id=context.organization_id,
                snapshot_id=snapshot_id,
                source_node_id=node_ids[group["source_key"]],
                target_node_id=node_ids[group["target_key"]],
                relationship_type=group["relationship_type"],
                evidence_revision_ref=group["evidence_revision_ref"],
                weight=group["weight"],
            )
            for group in edge_groups
        ]
        if edge_rows:
            KnowledgeGraphEdge.objects.using(using).bulk_create(
                edge_rows, batch_size=500
            )
    stats = dict(plan.stats)
    stats.update(
        {
            "edge_count": len(edge_rows),
            "relationship_count": sum(group["weight"] for group in edge_groups),
            "self_edges_skipped": self_edges_skipped,
            "binds_source_edge_count": sum(
                1
                for group in edge_groups
                if group["relationship_type"] == "binds_source"
            ),
            "used_by_brief_edge_count": sum(
                1
                for group in edge_groups
                if group["relationship_type"] == "used_by_brief"
            ),
        }
    )
    return {
        "node_count": len(node_rows),
        "edge_count": len(edge_rows),
        "stats": stats,
    }


def _open_snapshot(
    context: KnowledgeRequestContext,
    *,
    snapshot_day: date,
    using: str,
) -> uuid.UUID:
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        snapshot = KnowledgeGraphSnapshot.objects.using(using).create(
            organization_id=context.organization_id,
            snapshot_day=snapshot_day,
            status=KnowledgeGraphSnapshot.Status.BUILDING,
            stats={},
        )
    return snapshot.id


def _delete_snapshot_rows(*, snapshot_id: uuid.UUID, using: str) -> None:
    KnowledgeGraphEdge.objects.using(using).filter(snapshot_id=snapshot_id).delete()
    KnowledgeGraphNode.objects.using(using).filter(snapshot_id=snapshot_id).delete()


def _promote_snapshot(
    context: KnowledgeRequestContext,
    *,
    snapshot_id: uuid.UUID,
    counts: Mapping[str, Any],
    snapshot_day: date,
    using: str,
) -> str | None:
    """Retire the prior ready snapshot and flip the new one in one transaction.

    The delete precedes the flip INSIDE the single transaction only because the
    one-ready-snapshot unique index is checked on the UPDATE; the observable
    effect is the atomic replacement the ADR records.
    """

    replaced_id: str | None = None
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        prior_ready = (
            KnowledgeGraphSnapshot.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                status=KnowledgeGraphSnapshot.Status.READY,
            )
            .order_by("-snapshot_day", "-id")
            .first()
        )
        if prior_ready is not None:
            replaced_id = str(prior_ready.id)
            _delete_snapshot_rows(snapshot_id=prior_ready.id, using=using)
            KnowledgeGraphSnapshot.objects.using(using).filter(
                id=prior_ready.id
            ).delete()
        stats = dict(counts["stats"])
        stats["as_of"] = snapshot_day.isoformat()
        updated = (
            KnowledgeGraphSnapshot.objects.using(using)
            .filter(
                id=snapshot_id,
                organization_id=context.organization_id,
                status=KnowledgeGraphSnapshot.Status.BUILDING,
            )
            .update(
                status=KnowledgeGraphSnapshot.Status.READY,
                node_count=counts["node_count"],
                edge_count=counts["edge_count"],
                stats=stats,
                built_at=timezone.now(),
            )
        )
        if updated != 1:
            raise KnowledgeServiceError(
                "graph snapshot promotion lost its building row"
            )
    return replaced_id


def _alert_organization(
    context: KnowledgeRequestContext,
    *,
    using: str,
) -> Any:
    """Load the organization instance the alert store assigns to its FK.

    ``AlertEvent.organization`` is a plain FK, so the store requires an
    instance rather than a bare UUID. The alert must still land when the build
    failed before its own reads ran, so this is the alert path's own read.
    """

    from users.models import Organization

    organization = (
        Organization.objects.using(using).filter(id=context.organization_id).first()
    )
    if organization is None:
        raise KnowledgeServiceError(
            "graph snapshot alert requires the organization row on the bound alias"
        )
    return organization


def _bind_alert_scope(context: KnowledgeRequestContext, *, using: str) -> None:
    """Bind the organization GUC for the alert write whenever RLS is on.

    Deliberately not ``_bind_database_scope``: that helper refuses when
    ``TENANT_RLS_ENABLED`` is off, and this alert must still land on exactly
    that failure path. ``bind_organization_session`` is the same primitive the
    helper uses, without the flag refusal, and the alert table's own policy is
    fail-closed whenever RLS is on.
    """

    from tenancy.rls import bind_organization_session

    if not bind_organization_session(str(context.organization_id), using=using):
        raise KnowledgeServiceError("graph snapshot alert scope could not be bound")


def _raise_failure_alert(
    context: KnowledgeRequestContext,
    *,
    snapshot_day: date,
    error: BaseException,
    using: str,
) -> None:
    organization = _alert_organization(context, using=using)
    with transaction.atomic(using=using):
        _bind_alert_scope(context, using=using)
        upsert_deduplicated_alert_event(
            organization=organization,
            dedupe_key=ALERT_DEDUPE_KEY,
            category="system",
            severity=alert_error_severity(),
            title="Knowledge graph snapshot build failed",
            message=(
                f"The nightly knowledge graph snapshot build for "
                f"{snapshot_day.isoformat()} failed with {type(error).__name__}. "
                "The previous ready snapshot keeps serving until the next "
                "successful build."
            ),
            payload={
                "snapshot_day": snapshot_day.isoformat(),
                "error_type": type(error).__name__,
                "error": str(error)[:1000],
            },
            using=using,
        )


def _resolve_failure_alert(context: KnowledgeRequestContext, *, using: str) -> None:
    organization = _alert_organization(context, using=using)
    with transaction.atomic(using=using):
        _bind_alert_scope(context, using=using)
        resolve_deduplicated_alert_event(
            organization=organization,
            dedupe_key=ALERT_DEDUPE_KEY,
            resolved_at=timezone.now(),
            using=using,
        )


def _fail_snapshot(
    context: KnowledgeRequestContext,
    *,
    snapshot_id: uuid.UUID | None,
    snapshot_day: date,
    error: BaseException,
    using: str,
) -> None:
    """Mark the failed build, drop its partial rows, and alert. Never swallows."""

    try:
        with transaction.atomic(using=using):
            _bind_database_scope(context, using=using)
            if snapshot_id is not None:
                _delete_snapshot_rows(snapshot_id=snapshot_id, using=using)
                KnowledgeGraphSnapshot.objects.using(using).filter(
                    id=snapshot_id,
                    organization_id=context.organization_id,
                ).update(
                    status=KnowledgeGraphSnapshot.Status.FAILED,
                    built_at=timezone.now(),
                    stats={
                        "failed": True,
                        "snapshot_day": snapshot_day.isoformat(),
                        "error_type": type(error).__name__,
                        "error": str(error)[:1000],
                    },
                )
        _raise_failure_alert(
            context, snapshot_day=snapshot_day, error=error, using=using
        )
    except Exception as cleanup_error:
        raise KnowledgeServiceError(
            "graph snapshot build failed and its failure handling also failed: "
            f"{cleanup_error}"
        ) from error


def build_snapshot(
    context: KnowledgeRequestContext,
    *,
    as_of: datetime,
) -> dict[str, Any]:
    """Build, promote, and retire snapshots for one organization."""

    _validate_context(context, write=True)
    as_of = _parse_observed_at(as_of)
    snapshot_day = as_of.astimezone(dt_timezone.utc).date()
    using = current_tenant_db_alias()
    started = time.monotonic()
    snapshot_id: uuid.UUID | None = None
    promoted = False
    try:
        node_cap = _node_cap_for_organization(context, using=using)
        request_hash = _request_hash(BUILD_OPERATION, as_of.isoformat(), node_cap)
        with transaction.atomic(using=using):
            _bind_database_scope(context, using=using)
            replay = _existing_replay(
                context, operation=BUILD_OPERATION, request_hash=request_hash
            )
            if replay is not None:
                return _with_receipt(*replay)
        snapshot_id = _open_snapshot(context, snapshot_day=snapshot_day, using=using)
        # Admission reads every accepted projection and revision. Those tables
        # are RLS-guarded, so the scan must run inside the bound transaction;
        # an unbound read under a non-BYPASSRLS role sees zero rows and builds
        # an empty "ready" snapshot that retires the last good one.
        with transaction.atomic(using=using):
            _bind_database_scope(context, using=using)
            plan = _admission_plan(context, using=using, node_cap=node_cap)
        counts = _materialize(
            context, snapshot_id=snapshot_id, plan=plan, using=using
        )
        replaced_id = _promote_snapshot(
            context,
            snapshot_id=snapshot_id,
            counts=counts,
            snapshot_day=snapshot_day,
            using=using,
        )
        promoted = True
        _resolve_failure_alert(context, using=using)
        result = {
            "snapshot_id": str(snapshot_id),
            "snapshot_day": snapshot_day.isoformat(),
            "node_count": counts["node_count"],
            "edge_count": counts["edge_count"],
            "stats": counts["stats"],
            "replaced_snapshot_id": replaced_id,
        }
        with transaction.atomic(using=using):
            _bind_database_scope(context, using=using)
            receipt = _record_result(
                context,
                operation=BUILD_OPERATION,
                request_hash=request_hash,
                result=result,
                started=started,
                object_count=counts["node_count"],
                metadata={
                    "snapshot_day": snapshot_day.isoformat(),
                    "node_cap": node_cap,
                },
            )
    except Exception as exc:
        if not promoted:
            _fail_snapshot(
                context,
                snapshot_id=snapshot_id,
                snapshot_day=snapshot_day,
                error=exc,
                using=using,
            )
        raise
    return _with_receipt(result, receipt)


def latest_ready_snapshot(
    context: KnowledgeRequestContext,
) -> KnowledgeGraphSnapshot | None:
    """Return the organization's serving snapshot, or ``None`` before any build."""

    _validate_context(context, write=False)
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        return (
            KnowledgeGraphSnapshot.objects.using(using)
            .filter(
                organization_id=context.organization_id,
                status=KnowledgeGraphSnapshot.Status.READY,
            )
            .order_by("-snapshot_day", "-built_at", "-id")
            .first()
        )


def _bounded_page(offset: int, limit: int, ceiling: int) -> tuple[int, int]:
    offset = int(offset)
    limit = int(limit)
    if offset < 0 or not 1 <= limit <= ceiling:
        raise KnowledgeServiceError(
            f"page limit must be between 1 and {ceiling}, offset non-negative"
        )
    return offset, limit


def graph_node_page(
    context: KnowledgeRequestContext,
    *,
    snapshot_id: uuid.UUID,
    node_kind: str = "",
    offset: int = 0,
    limit: int = NODE_PAGE_LIMIT,
) -> list[KnowledgeGraphNode]:
    """Bounded, org-scoped page of one snapshot's nodes."""

    _validate_context(context, write=False)
    offset, limit = _bounded_page(offset, limit, NODE_PAGE_LIMIT)
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        queryset = KnowledgeGraphNode.objects.using(using).filter(
            organization_id=context.organization_id,
            snapshot_id=snapshot_id,
        )
        if node_kind:
            queryset = queryset.filter(node_kind=node_kind)
        return list(
            queryset.order_by("node_kind", "subject_key", "id")[offset : offset + limit]
        )


def graph_edge_page(
    context: KnowledgeRequestContext,
    *,
    snapshot_id: uuid.UUID,
    source_node_id: uuid.UUID | None = None,
    offset: int = 0,
    limit: int = EDGE_PAGE_LIMIT,
) -> list[KnowledgeGraphEdge]:
    """Bounded, org-scoped page of one snapshot's edges."""

    _validate_context(context, write=False)
    offset, limit = _bounded_page(offset, limit, EDGE_PAGE_LIMIT)
    using = current_tenant_db_alias()
    with transaction.atomic(using=using):
        _bind_database_scope(context, using=using)
        queryset = KnowledgeGraphEdge.objects.using(using).filter(
            organization_id=context.organization_id,
            snapshot_id=snapshot_id,
        )
        if source_node_id is not None:
            queryset = queryset.filter(source_node_id=source_node_id)
        return list(
            queryset.order_by(
                "relationship_type", "source_node_id", "target_node_id", "id"
            )[offset : offset + limit]
        )


__all__ = [
    "ALERT_DEDUPE_KEY",
    "BUILD_OPERATION",
    "DEFAULT_NODE_CAP",
    "EDGE_PAGE_LIMIT",
    "MAX_NODE_CAP",
    "NODE_CAP_SETTING",
    "NAME_RESOLUTION_FETCH_CHUNK",
    "NODE_PAGE_LIMIT",
    "build_snapshot",
    "graph_edge_page",
    "graph_node_page",
    "latest_ready_snapshot",
]
