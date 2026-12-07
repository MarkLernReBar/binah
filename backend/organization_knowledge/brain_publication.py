"""Publish an accepted native Brain page into the accepted-knowledge serving store.

WHY THIS MODULE EXISTS
----------------------
The Brain keeps two stores. ``BrainPage`` / ``BrainClaim`` is the authoring and
review store a person works in. ``AcceptedKnowledgeProjection`` /
``AcceptedKnowledgeRevision`` is the serving store that every motion reads:
per-recipient email copy (``get_relevant_organization_knowledge``), the Builder's
wiki graph, and Research's profile-lens claims read. Accepting a page writes the
first store and nothing at all into the second, so an accepted typed page is
invisible to those three readers.

Measured before this module (BR-1, scratch database, real services): a typed
``voice-and-rules`` page with two accepted claims, accepted through
``brain_review.proposal_preview`` + ``brain_review.accept``, returned
``claim_count=0`` from ``get_relevant_organization_knowledge`` both before and
after acceptance, while ``brain_reads.search_accepted`` returned the page. The
same read returned ``claim_count=1`` for a claim published through
``services.publish`` -> ``derivation.compile_candidate`` ->
``lifecycle.publish_accepted``. Same database, same process: the only difference
was which table the claim lived in.

WHAT PUBLISHES, AND FROM WHERE
------------------------------
Only an ACCEPTED, NATIVE (``source_projection_id`` NULL) Brain page whose
``page_type`` is in :data:`SERVING_PAGE_TYPES`. A source-backed page mirrors an
accepted revision that is already served, so publishing it would serve the same
text twice; every legacy page type describes a dataset row, not knowledge a draft
may quote.

One page produces:

* **one claim for the page itself** — the title plus a plain-text excerpt of the
  body bounded to :data:`EXCERPT_CHARS`, never cut inside a word — and
* **one claim per accepted** :class:`~organization_knowledge.models.BrainClaim`,
  carrying that claim's own text, source reference, observation time and
  confidence.

Every publication reuses the existing lifecycle chain (``services.publish`` ->
``derivation.compile_candidate`` -> ``lifecycle.publish_accepted``); nothing here
duplicates a step of it, and no read path changes.

IDENTITY, AND WHY THE ORGANIZATION ID IS NOT THE SUBJECT
--------------------------------------------------------
An accepted projection is unique per
``(organization, publisher_key, object_type, subject_ref)`` and
``publish_accepted`` supersedes the previous revision of that projection. The
organization id therefore cannot be the subject for more than one claim: BR-1's
scale fixture published six org-anchored claims under ``subject_ref = <org id>``
and ended with ONE current claim. Using the org id here would collapse 211 pages
into a single claim, which is the failure this module exists to remove.

So the subject names the thing that supersedes independently:

* ``brain-page:<page id>`` for the page claim;
* ``brain-page:<page id>:claim:<claim id>`` for a BrainClaim.

The organization anchor rides in ``anchor_refs`` as ``organization:<org id>``.
``lifecycle._dimension_selection`` admits a revision whose anchors intersect the
request's anchors when it carries no context dimensions and the profile inherits
unscoped knowledge — the same gate every existing org-wide claim passes — so an
org-anchored read (idempotent per recipient, per sequence or for the org) sees it.
A page's own ``source_refs`` stay in the payload and in the intake evidence:
they are provenance, not a scope claim, and putting them in ``anchor_refs`` would
make a specific anchor dominate the admission test and hide the page from the
org-anchored read.

IDEMPOTENT AND REVERSIBLE
-------------------------
Each claim's payload carries a fingerprint of the semantic fields it was built
from. Before writing, the current ACTIVE accepted revision of that projection is
compared by payload equality; an unchanged page writes NOTHING. An edited page
produces a new fingerprint, which names new idempotency keys, so the chain lands
a superseding revision on the same projection instead of mutating an accepted
one. A page that leaves service — retired, no longer accepted, no longer a
serving type, deleted — has every published claim retracted through
``lifecycle.retract_accepted``.

A retraction is TERMINAL for one projection: ``lifecycle.retract_accepted`` flips
the status and keeps the revision history, so re-publishing onto it would restart
its revision numbering and collide with the rows it already has. A page that comes
back therefore publishes under a new projection identity — ``brain-page:<page
id>:v2``, then ``:v3`` — and the retracted projection stays retracted, which is
what it attests. The base key (:func:`page_identity`) remains the stable name an
operator and a probe use; ``publication_subject`` resolves which live subject a
publication writes to. Every idempotency key names that live subject, so a
re-accept after a retraction is a distinct publish-compile-accept request rather
than a replay that would answer "accepted" over a retracted projection.

WHO AUTHORIZED THE CLAIM, HONESTLY. A page accepted through the review service has
a ``BrainReviewDecision``, and that row is the approval reference under the human
authority ``brain_review_acceptance``. A page accepted before decisions were
recorded (the legacy backfill, ``migrations/0018``) has none, and no receipt is
invented for it: it publishes under ``brain_page_projection``, a deterministic
policy. Both authorities are registered on the same publisher.

TENANCY
-------
Every statement filters ``organization_id`` and runs under
``tenant_database_unit_if_unbound`` on the caller's alias. There is no
``using="default"`` literal in this module.

THE ONE SWITCH
--------------
``Organization.settings["brain_publish_on_accept"]`` (default absent = OFF),
following ``consolidation.FLAG`` (``knowledge_consolidation_enabled``), which is
read as ``(organization.settings or {}).get(flag) is not True``. Set it with a
shell or the admin on the organization row::

    Organization.objects.filter(id=<uuid>).update(
        settings={**organization.settings, "brain_publish_on_accept": True}
    )

The setting travels WITH the organization while the Brain has one release, and it
is reversible: turning it off stops the hook; already-published claims stay until
the page changes or the command retracts them.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Mapping

from django.db import transaction
from django.db.models import Q

from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import tenant_database_unit_if_unbound

from .derivation import compile_candidate
from .lifecycle import publish_accepted, retract_accepted
from .models import (
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRevision,
    BrainClaim,
    BrainPage,
    BrainReviewDecision,
)
from .registries import (
    AcceptanceAuthorityContract,
    AcceptedPublisherContract,
    ClaimTypeContract,
    knowledge_registry,
    RegistryContribution,
)
from .services import (
    WRITE_PERMISSION,
    KnowledgeRequestContext,
    publish,
)

logger = logging.getLogger(__name__)

#: One switch per organization; absent or not exactly ``True`` means OFF.
FLAG = "brain_publish_on_accept"

#: Provider/route the publication is issued under. One publisher, two claim
#: families, so a reader can tell a Brain-derived claim from every other source.
PROVIDER_KEY = "brain_page"
PUBLISHER_KEY = "brain_page_publisher"
#: The acceptance authority for a page whose reviewer decision is recorded.
AUTHORITY_KEY = "brain_review_acceptance"
#: The authority for a page accepted before decisions were recorded (the legacy
#: backfill, migrations/0018). It is a DETERMINISTIC projection of a status that is
#: already ``accepted``; it is never dressed up as a human receipt.
LEGACY_AUTHORITY_KEY = "brain_page_projection"
COMPILER_KEY = "brain_page_publication"
COMPILER_VERSION = "v1"

#: ``object_type`` labels for the two families (declared in ``object_types``).
OBJECT_TYPE_PAGE = "brain_page"
OBJECT_TYPE_CLAIM = "brain_claim"
CLAIM_TYPE_PAGE = "brain_page"
CLAIM_TYPE_CLAIM = "brain_page_claim"

#: The epistemic class of an accepted page: a person asserted this text. It is
#: inside every read's default class set, so the claim is served by default.
EPISTEMIC_CLASS = "asserted"

#: Body characters carried into the prompt projection. The accepted read renders
#: a claim's whole text up to 4,000 characters, so this bounds the claim to what
#: the prompt can honestly carry while leaving room for several pages inside the
#: default 12,000-token context budget.
EXCERPT_CHARS = 900

#: Page types whose content a draft, a research question or a Builder turn may
#: quote. ONE table, ordered for stable output. Everything else is not served:
#: ``user`` (people), ``preference``, ``goal-metric``, ``tech-stack``,
#: ``buying-signal``, ``customer-proof`` (needs a citation-permission field
#: first), ``talk-track`` (exemplars arrive with the exemplar slice),
#: ``sequence-pattern``, ``gtm-motion``, ``org-hierarchy``, ``conflict``,
#: ``open-question``, and every legacy type (``index``, ``outcome``, ``source``,
#: ``agent``, ``company``, ``account``, ``person``, ``concept``, ``play``,
#: ``fact``).
SERVING_PAGE_TYPES: tuple[str, ...] = (
    "company-description",
    "product",
    "segment",
    "icp",
    "persona",
    "positioning",
    "messaging",
    "voice-and-rules",
    "guardrail",
    "pricing",
    "competitor",
    "objection",
    "battle-card",
    "talk-track",
    "buying-signal",
    "gtm-motion",
    "sequence-pattern",
    "decision",
    "glossary",
)
_SERVING_PAGE_TYPE_SET = frozenset(SERVING_PAGE_TYPES)

#: ``AcceptedKnowledgeProjection.subject_ref`` and the idempotency-key column
#: bound these strings; a page-plus-claim identity is well inside both.
_SUBJECT_REF_MAX = 512

_PAGE_KEY_PREFIX = "brain-page:"


def serving_page_types() -> tuple[str, ...]:
    """The served page types, in the one order every output uses."""

    return SERVING_PAGE_TYPES


def is_serving_page(page: BrainPage | Mapping[str, Any]) -> bool:
    """True only for an accepted, native page of a serving type (or referenceable customer-proof)."""

    if _page_field(page, "status") != BrainPage.Status.ACCEPTED or _page_field(
        page, "source_projection_id"
    ):
        return False
    page_type = _page_field(page, "page_type")
    if page_type in _SERVING_PAGE_TYPE_SET:
        return True
    if page_type == "customer-proof":
        facets = _page_field(page, "facets")
        return isinstance(facets, Mapping) and facets.get("referenceable") is True
    return False


def brain_publish_on_accept(organization: Any) -> bool:
    """The per-organization switch. Absent, null or false all mean OFF."""

    settings = getattr(organization, "settings", None) or {}
    return settings.get(FLAG) is True


# --- the desired publication -------------------------------------------------


@dataclass(frozen=True)
class PublicationClaim:
    """One claim this module would publish, and where it belongs."""

    identity: str
    object_type: str
    claim_type: str
    payload: Mapping[str, Any]
    source_ref: str
    observed_at: datetime
    as_of: datetime
    authority_key: str
    approval_receipt_ref: str

    @property
    def fingerprint(self) -> str:
        return str(self.payload.get("fingerprint") or "")


@dataclass(frozen=True)
class ReconcileResult:
    """What one page's reconciliation did, or would do."""

    page_id: str
    slug: str
    page_type: str
    status: str
    published: int = 0
    unchanged: int = 0
    retracted: int = 0
    published_identities: tuple[str, ...] = ()
    retracted_identities: tuple[str, ...] = ()
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "page_id": self.page_id,
            "slug": self.slug,
            "page_type": self.page_type,
            "status": self.status,
            "published": self.published,
            "unchanged": self.unchanged,
            "retracted": self.retracted,
            "published_identities": list(self.published_identities),
            "retracted_identities": list(self.retracted_identities),
            "reason": self.reason,
        }


def page_identity(page: BrainPage | Mapping[str, Any]) -> str:
    """The stable subject of a page's own claim."""

    return f"{_PAGE_KEY_PREFIX}{_page_field(page, 'id')}"


def claim_identity(page: BrainPage | Mapping[str, Any], claim: Any) -> str:
    """The stable subject of one BrainClaim's published claim."""

    return f"{page_identity(page)}:claim:{_page_field(claim, 'id')}"


def page_excerpt(body: str, *, limit: int = EXCERPT_CHARS) -> str:
    """Plain text of the first ``limit`` characters, never cut inside a word.

    Whitespace runs collapse to one space so a markdown table or an indented block
    does not spend the budget on layout; a cut adds an ellipsis, because a silent
    cut reads as the end of the sentence.
    """

    text = " ".join(str(body or "").split())
    if len(text) <= limit:
        return text
    window = text[: max(1, limit)]
    cut = window.rfind(" ")
    if cut > 0:
        window = window[:cut]
    return f"{window.rstrip(' ,;:.-')}…"


def page_claim_text(page: BrainPage | Mapping[str, Any]) -> str:
    """The title plus the excerpt, which is what a draft can quote."""

    title = str(_page_field(page, "title") or "").strip()
    excerpt = page_excerpt(str(_page_field(page, "body") or ""))
    if not excerpt:
        return title
    return f"{title}: {excerpt}"


def _page_field(page: Any, name: str) -> Any:
    if isinstance(page, Mapping):
        return page.get(name)
    return getattr(page, name, None)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def _fingerprint(material: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()


def _source_refs(page: BrainPage) -> list[str]:
    """The page's source references, as readable strings.

    ``BrainPage.source_refs`` holds ``{source_ref, as_of}`` objects for a bundle-
    loaded page and plain strings for older rows, so a dict is read through the
    keys that name a source and anything else is dropped rather than rendered as a
    Python repr in a claim a draft can quote.
    """

    refs = _page_field(page, "source_refs")
    if not isinstance(refs, (list, tuple)):
        return []
    values: list[str] = []
    for value in refs:
        if isinstance(value, Mapping):
            text = next(
                (
                    str(value.get(key) or "").strip()
                    for key in ("source_ref", "url", "slug", "ref", "id")
                    if str(value.get(key) or "").strip()
                ),
                "",
            )
        else:
            text = str(value or "").strip()
        if text:
            values.append(text)
    return values[:20]


def _approval_receipt_refs(page: BrainPage) -> tuple[str, dict[str, str]]:
    """The acceptance decision this publication rests on, page and per claim.

    A human authority needs a non-empty approval reference, and a blank one is
    never invented: a page with no recorded decision was accepted before decisions
    were recorded (the legacy backfill, migrations/0018) or written by a fixture,
    and it publishes under :data:`LEGACY_AUTHORITY_KEY` — a deterministic
    projection of an ``accepted`` status — instead of borrowing a human receipt it
    does not have. ``""`` therefore means "no decision recorded".
    """

    decisions = (
        BrainReviewDecision.objects.for_organization(page.organization_id)
        .filter(page_id=page.id, outcome=BrainReviewDecision.Outcome.ACCEPTED)
        .order_by("-created_at", "-id")
        .values_list("id", "claim_id")
    )
    by_claim: dict[str, str] = {}
    page_decision = ""
    for decision_id, claim_id in decisions:
        if claim_id is None and not page_decision:
            page_decision = f"brain-review-decision:{decision_id}"
        elif claim_id is not None:
            by_claim.setdefault(str(claim_id), f"brain-review-decision:{decision_id}")
    return page_decision, by_claim


def desired_claims(page: BrainPage, *, organization_id: str) -> list[PublicationClaim]:
    """Every claim this page should have, in a stable order, or none.

    This is the planning half of the publication and it reads the page's claims and
    review decisions, so it MUST be called inside a live tenant bind (the caller
    holds one: ``publish_brain_page`` and ``reconcile_organization`` open
    ``tenant_database_unit_if_unbound`` first). It writes nothing, which is why the
    dry run and the apply produce the same plan.
    """

    if not is_serving_page(page):
        return []
    page_decision, claim_decisions = _approval_receipt_refs(page)
    page_authority = AUTHORITY_KEY if page_decision else LEGACY_AUTHORITY_KEY
    anchor_ref = organization_anchor(organization_id)
    as_of = page.as_of
    source_refs = _source_refs(page)
    page_payload = {
        "schema_version": "brain_page_publication.v1",
        "text": page_claim_text(page),
        "page_id": str(page.id),
        "page_slug": page.slug,
        "page_type": page.page_type,
        "title": page.title,
        "as_of": as_of.isoformat(),
        "source_refs": source_refs,
        "anchor_refs": [anchor_ref],
    }
    page_payload["fingerprint"] = _fingerprint(
        {key: value for key, value in page_payload.items() if key != "fingerprint"}
    )
    claims: list[PublicationClaim] = [
        PublicationClaim(
            identity=page_identity(page),
            object_type=OBJECT_TYPE_PAGE,
            claim_type=CLAIM_TYPE_PAGE,
            payload=page_payload,
            source_ref=page_identity(page),
            observed_at=as_of,
            as_of=as_of,
            authority_key=page_authority,
            approval_receipt_ref=page_decision,
        )
    ]
    for claim in _accepted_claims(page):
        text = str(claim.text or "").strip()
        if not text:
            continue
        payload = {
            "schema_version": "brain_page_publication.v1",
            "text": text,
            "page_id": str(page.id),
            "page_slug": page.slug,
            "page_type": page.page_type,
            "source_ref": claim.source_ref,
            "observed_at": claim.observed_at.isoformat(),
            "confidence": claim.confidence or "",
            "anchor_refs": [anchor_ref],
        }
        payload["fingerprint"] = _fingerprint(
            {key: value for key, value in payload.items() if key != "fingerprint"}
        )
        claim_decision = claim_decisions.get(str(claim.id), page_decision)
        claims.append(
            PublicationClaim(
                identity=claim_identity(page, claim),
                object_type=OBJECT_TYPE_CLAIM,
                claim_type=CLAIM_TYPE_CLAIM,
                payload=payload,
                source_ref=claim_identity(page, claim),
                observed_at=claim.observed_at,
                as_of=as_of,
                authority_key=AUTHORITY_KEY if claim_decision else LEGACY_AUTHORITY_KEY,
                approval_receipt_ref=claim_decision,
            )
        )
    return claims


def _accepted_claims(page: BrainPage) -> list[BrainClaim]:
    return list(
        BrainClaim.objects.for_organization(page.organization_id)
        .filter(page_id=page.id, status=BrainClaim.Status.ACCEPTED)
        .order_by("observed_at", "id")
    )


def organization_anchor(organization_id: str) -> str:
    return f"organization:{organization_id}"


# --- registry contracts ------------------------------------------------------


def register_brain_publication_contracts() -> None:
    """Register the publication route once, beside the reflection contracts."""

    knowledge_registry.register(
        RegistryContribution(
            claim_types=(
                ClaimTypeContract(CLAIM_TYPE_PAGE, "v1", "low", "organization_knowledge"),
                ClaimTypeContract(CLAIM_TYPE_CLAIM, "v1", "low", "organization_knowledge"),
            ),
            authorities=(
                AcceptanceAuthorityContract(
                    AUTHORITY_KEY,
                    "v1",
                    "human",
                    "organization_knowledge",
                    (CLAIM_TYPE_PAGE, CLAIM_TYPE_CLAIM),
                ),
                AcceptanceAuthorityContract(
                    LEGACY_AUTHORITY_KEY,
                    "v1",
                    "deterministic_policy",
                    "organization_knowledge",
                    (CLAIM_TYPE_PAGE, CLAIM_TYPE_CLAIM),
                ),
            ),
            publishers=(
                AcceptedPublisherContract(
                    PUBLISHER_KEY,
                    "v1",
                    "organization_knowledge",
                    (CLAIM_TYPE_PAGE, CLAIM_TYPE_CLAIM),
                    (AUTHORITY_KEY, LEGACY_AUTHORITY_KEY),
                    "v1",
                ),
            ),
        )
    )


def _registry_configuration(organization_id: str):
    """Pin every loaded registry version, exactly as the routed handler does.

    Reused rather than restated: one module owns the configuration shape, and a
    second copy here would drift the moment a contract is added.
    """

    from .platform_service_handlers import _registry_configuration as build

    return build(
        SimpleNamespace(organization=SimpleNamespace(id=str(organization_id)))
    )


# --- writing -----------------------------------------------------------------


def _context(
    context: KnowledgeRequestContext,
    *,
    step: str,
    identity: str,
    fingerprint: str,
) -> KnowledgeRequestContext:
    """A distinct request id per lifecycle step, so receipts never collide.

    ``identity`` is the live SUBJECT, not the stable base key: a re-publication
    after a retraction writes a different subject (see
    :func:`publication_subject`), so its request id differs and the replay guard
    does not refuse it as "reused for a different request".
    """

    material = f"{identity}:{fingerprint}"
    suffix = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return replace(
        context,
        request_id=f"{context.request_id}:{PUBLISHER_KEY}:{step}:{suffix}",
        purpose=f"publish accepted Brain page ({step})",
    )


def _current_payloads(
    organization_id: str,
    projections: Sequence[AcceptedKnowledgeProjection],
    *,
    using: str,
) -> dict[tuple[str, str], tuple[dict[str, Any], int]]:
    """The payload and revision number of every ACTIVE projection, batched.

    Keyed by ``(object_type, subject_ref)`` because that is the projection's
    identity. Two statements for a page, regardless of how many claims it holds.
    """

    active = {
        (projection.object_type, projection.subject_ref): projection
        for projection in projections
        if projection.status == AcceptedKnowledgeProjection.Status.ACTIVE
        and projection.current_revision_id
    }
    if not active:
        return {}
    revisions = AcceptedKnowledgeRevision.objects.using(using).filter(
        organization_id=organization_id,
        id__in=[projection.current_revision_id for projection in active.values()],
    )
    state_by_revision = {
        revision.id: (dict(revision.payload), revision.revision_number)
        for revision in revisions
    }
    return {
        identity: state_by_revision[projection.current_revision_id]
        for identity, projection in active.items()
        if projection.current_revision_id in state_by_revision
    }


def publication_subject(
    base: str, projections: Sequence[AcceptedKnowledgeProjection]
) -> str:
    """The subject this publication writes to, given what already exists.

    ``base`` is the stable key an operator and a test name — ``brain-page:<page
    id>`` or ``brain-page:<page id>:claim:<claim id>``. The live SUBJECT is that
    key for the first publication life, and ``base:v<N>`` afterwards, because
    ``lifecycle.retract_accepted`` is terminal for a projection: the accepted
    revision history stays, so re-publishing onto a retracted projection restarts
    its revision numbering and fails the ``(projection, revision number)`` unique
    constraint. A re-accepted page therefore gets a new projection identity, the
    retracted one stays retracted (which is what it attests), and both are reached
    through the same page because the payload carries the page id.
    """

    related = [
        projection
        for projection in projections
        if projection.subject_ref == base
        or projection.subject_ref.startswith(f"{base}:v")
    ]
    active = [
        projection
        for projection in related
        if projection.status == AcceptedKnowledgeProjection.Status.ACTIVE
    ]
    if active:
        return active[0].subject_ref
    if not related:
        return base
    return f"{base}:v{len(related) + 1}"


def _publish_one(
    context: KnowledgeRequestContext,
    claim: PublicationClaim,
    *,
    subject: str,
    anchor_ref: str,
) -> dict[str, Any]:
    registry = knowledge_registry
    configuration = _registry_configuration(context.organization_id)
    key_suffix = f"{subject}:{claim.fingerprint}"
    intake = publish(
        _context(
            context, step="publish", identity=subject, fingerprint=claim.fingerprint
        ),
        provider_key=PROVIDER_KEY,
        object_type=claim.object_type,
        source_ref=claim.source_ref,
        payload=dict(claim.payload),
        observed_at=claim.observed_at,
        idempotency_key=f"brain-publish:{key_suffix}",
    )

    def compile_page(request: Mapping[str, Any]) -> Mapping[str, Any]:
        return {
            "claim_type": claim.claim_type,
            "subject_ref": subject,
            "anchor_refs": [anchor_ref],
            "context_dimensions": {},
            "payload": dict(request["payload"]),
            "epistemic_class": EPISTEMIC_CLASS,
            "derivation": {
                "rule": "brain_page_publication.v1",
                "page_id": str(claim.payload.get("page_id") or ""),
                "page_slug": str(claim.payload.get("page_slug") or ""),
                "page_type": str(claim.payload.get("page_type") or ""),
            },
        }

    candidate = compile_candidate(
        _context(
            context, step="compile", identity=subject, fingerprint=claim.fingerprint
        ),
        source_revision_id=intake["revision_id"],
        compiler_key=COMPILER_KEY,
        compiler_version=COMPILER_VERSION,
        compiler_kind="deterministic",
        compiler=compile_page,
        idempotency_key=f"brain-compile:{key_suffix}",
    )
    accepted = publish_accepted(
        _context(
            context,
            step="accept",
            identity=subject,
            fingerprint=claim.fingerprint,
        ),
        registry=registry,
        configuration=configuration,
        candidate_id=candidate["candidate_id"],
        publisher_key=PUBLISHER_KEY,
        authority_key=claim.authority_key,
        object_type=claim.object_type,
        idempotency_key=f"brain-accepted:{key_suffix}",
        approval_receipt_ref=claim.approval_receipt_ref,
        effective_at=claim.as_of,
        as_of=claim.as_of,
    )
    return accepted


def _retract_identity(
    context: KnowledgeRequestContext,
    *,
    organization_id: str,
    projection: AcceptedKnowledgeProjection,
    reason: str,
    using: str,
) -> str | None:
    """Retract the claim this publication owns for one projection.

    ``retract_accepted`` requires the retraction authority to match the
    publication authority and the current revision to be exactly the one named;
    both come from the stored revision, never from the caller.
    """

    revision = (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=organization_id,
            id=projection.current_revision_id,
        )
        .first()
        if projection.current_revision_id
        else None
    )
    if revision is None:
        return None
    retract_accepted(
        _context(
            context,
            step="retract",
            identity=projection.subject_ref,
            fingerprint=str(revision.id),
        ),
        projection_id=projection.id,
        reason=reason[:255],
        authority_key=revision.authority_key,
        authority_receipt_ref=f"brain-page-retraction:{revision.id}",
        idempotency_key=f"brain-retract:{projection.subject_ref}:{revision.id}",
        expected_current_revision_id=revision.id,
    )
    return projection.subject_ref


def _published_projections(
    organization_id: str,
    *,
    using: str,
    page_key: str | None = None,
) -> list[AcceptedKnowledgeProjection]:
    query = AcceptedKnowledgeProjection.objects.using(using).filter(
        organization_id=organization_id,
        publisher_key=PUBLISHER_KEY,
    )
    if page_key is not None:
        query = query.filter(
            Q(subject_ref=page_key) | Q(subject_ref__startswith=f"{page_key}:claim:")
        )
    return list(query.order_by("object_type", "subject_ref"))


def _page_key_of(subject_ref: str) -> str:
    return str(subject_ref).split(":claim:", 1)[0]


def publish_brain_page(
    context: KnowledgeRequestContext,
    page: BrainPage,
    *,
    apply: bool = True,
    using: str | None = None,
    retract_reason: str = "Brain page is no longer accepted knowledge",
) -> ReconcileResult:
    """Reconcile ONE page into the serving store, or report what apply would do.

    ``apply=False`` is the command's dry run: identical reads, identical decisions,
    no chain call and no retraction, so ``--apply`` publishes exactly what the dry
    run named. Every write stays inside the caller's tenant bind.
    """

    alias = using or current_tenant_db_alias()
    organization_id = str(context.organization_id)
    if not is_serving_page(page):
        return ReconcileResult(
            page_id=str(page.id),
            slug=page.slug,
            page_type=page.page_type,
            status="skipped",
            reason="not_serving",
        )
    # Publication is the WIDER door -- it feeds content generation, the Builder
    # catalogue and Research -- so it carries the same visibility gate as the
    # reads, before anything is compiled (D50 clause 4). Without this a
    # ``role``-only pricing page is published org-wide and the leak the contract
    # records is live again. A private page is never published; a page whose
    # target does not resolve is skipped with its named reason, and the
    # reconciling command reports that row instead of failing the acceptance.
    from users.models import Organization

    from .brain_visibility import publication_allowed

    organization = Organization.objects.filter(id=context.organization_id).first()
    allowed, refusal = publication_allowed(page, organization=organization)
    if not allowed:
        return ReconcileResult(
            page_id=str(page.id),
            slug=page.slug,
            page_type=page.page_type,
            status="skipped",
            reason=f"visibility:{refusal}",
        )
    desired = desired_claims(page, organization_id=organization_id)
    desired_by_identity = {claim.identity: claim for claim in desired}
    published: list[str] = []
    retracted: list[str] = []
    unchanged = 0
    with tenant_database_unit_if_unbound(organization_id, using=alias):
        existing = _published_projections(
            organization_id, using=alias, page_key=page_identity(page)
        )
        live_subjects = {
            claim.identity: publication_subject(claim.identity, existing)
            for claim in desired
        }
        current_by_identity = _current_payloads(
            organization_id, existing, using=alias
        )
        required_retractions = [
            projection
            for projection in existing
            if projection.status == AcceptedKnowledgeProjection.Status.ACTIVE
            and projection.subject_ref not in live_subjects
        ]
        for claim in desired:
            subject = live_subjects[claim.identity]
            identity = (claim.object_type, subject)
            current = current_by_identity.get(identity)
            if current is not None and current[0] == dict(claim.payload):
                unchanged += 1
                continue
            if not apply:
                published.append(subject)
                continue
            with transaction.atomic(using=alias):
                _publish_one(
                    context,
                    claim,
                    subject=subject,
                    anchor_ref=organization_anchor(organization_id),
                )
            published.append(subject)
        for projection in required_retractions:
            if not apply:
                retracted.append(projection.subject_ref)
                continue
            with transaction.atomic(using=alias):
                identity = _retract_identity(
                    context,
                    organization_id=organization_id,
                    projection=projection,
                    reason=retract_reason,
                    using=alias,
                )
            if identity is not None:
                retracted.append(identity)
    if published and retracted:
        status = "published_and_retracted"
    elif published:
        status = "published"
    elif retracted:
        status = "retracted"
    else:
        status = "unchanged"
    return ReconcileResult(
        page_id=str(page.id),
        slug=page.slug,
        page_type=page.page_type,
        status=status,
        published=len(published),
        unchanged=unchanged,
        retracted=len(retracted),
        published_identities=tuple(published),
        retracted_identities=tuple(retracted),
    )


def reconcile_organization(
    organization: Any,
    *,
    context: KnowledgeRequestContext | None = None,
    apply: bool = False,
    using: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Reconcile an organization in BOTH directions, in one bounded pass.

    Direction one: every accepted native page of a serving type is published, or
    is reported as needing publication (the "accepted but not yet published" row).
    Direction two: every claim this publisher already published whose page is now
    absent, not accepted, not serving or not native is retracted — so a page that
    stops serving does not keep serving through a stale claim.

    One page's failure is recorded and the pass continues: a single malformed page
    must never stop a 200-page reconciliation, and the failed page stays in
    ``accepted_but_not_yet_published`` for the next run.
    """

    alias = using or current_tenant_db_alias()
    organization_id = str(organization.id)
    context = context or _system_context(organization)
    results: list[ReconcileResult] = []
    failures: dict[str, str] = {}
    pages = (
        BrainPage.objects.for_organization(organization_id)
        .filter(
            status=BrainPage.Status.ACCEPTED,
            source_projection_id__isnull=True,
        )
        .filter(
            Q(page_type__in=SERVING_PAGE_TYPES)
            | Q(page_type="customer-proof", facets__referenceable=True)
        )
        .order_by("page_type", "slug", "id")
    )
    if limit is not None:
        pages = pages[:limit]
    # A bounded run (``--limit``) examines a WINDOW of the accepted pages, so
    # "this projection's page is not in the examined set" means "the window
    # excluded it", not "the page stopped serving". Retracting on that inference
    # would strip the serving store beyond the window, so a bounded run publishes
    # and updates inside its window and performs no retraction sweep at all.
    retraction_sweep = "skipped_limited" if limit is not None else "ran"
    retracted: list[str] = []
    with tenant_database_unit_if_unbound(organization_id, using=alias):
        page_rows = list(pages)
        page_keys = {page_identity(page) for page in page_rows}
        for page in page_rows:
            try:
                results.append(publish_brain_page(context, page, apply=apply, using=alias))
            except Exception as exc:  # noqa: BLE001 — one page never stops the pass
                logger.exception(
                    "brain_publication_failed organization=%s page_id=%s",
                    organization_id,
                    page.id,
                )
                failures[str(page.id)] = f"{page.slug}: {exc.__class__.__name__}"
        published_projections = _published_projections(organization_id, using=alias)
        orphaned = (
            []
            if limit is not None
            else [
                projection
                for projection in published_projections
                if projection.status == AcceptedKnowledgeProjection.Status.ACTIVE
                and _page_key_of(projection.subject_ref) not in page_keys
            ]
        )
        for projection in orphaned:
            if not apply:
                retracted.append(projection.subject_ref)
                continue
            try:
                with transaction.atomic(using=alias):
                    identity = _retract_identity(
                        context,
                        organization_id=organization_id,
                        projection=projection,
                        reason="Brain page is no longer a serving accepted page",
                        using=alias,
                    )
            except Exception as exc:  # noqa: BLE001 — one claim never stops the pass
                logger.exception(
                    "brain_retraction_failed organization=%s projection=%s",
                    organization_id,
                    projection.id,
                )
                failures[str(projection.id)] = (
                    f"{projection.subject_ref}: {exc.__class__.__name__}"
                )
                continue
            if identity is not None:
                retracted.append(identity)
        # Read inside the bind: an unbound read of a FORCED fail-closed table
        # returns zero rows, and the headline "accepted but not yet published"
        # would then name every page in production while passing here.
        active_page_keys = {
            _page_key_of(projection.subject_ref)
            for projection in published_projections
            if projection.status == AcceptedKnowledgeProjection.Status.ACTIVE
        }
    # "Accepted but not yet published" is the command's failure surface and its
    # reconcile target at once, and it is DERIVED from the accepted pages rather
    # than counted from this run's attempts: a page whose publish raised, a run
    # that crashed, and a page accepted while the hook was off all appear here
    # identically, and the next run clears them. In a dry run it names what
    # --apply would publish; after an apply it names only what is still missing.
    not_yet_published = [
        page.slug for page in page_rows if page_identity(page) not in active_page_keys
    ]
    return {
        "organization": organization_id,
        "mode": "apply" if apply else "dry-run",
        "retraction_sweep": retraction_sweep,
        "pages_examined": len(results),
        "pages_published": sum(
            1
            for result in results
            if result.status in {"published", "published_and_retracted"}
        ),
        "pages_unchanged": sum(1 for result in results if result.status == "unchanged"),
        "pages_retracted": sum(1 for result in results if result.status == "retracted"),
        "claims_published": sum(result.published for result in results),
        "claims_unchanged": sum(result.unchanged for result in results),
        "claims_retracted": len(retracted) + sum(result.retracted for result in results),
        "accepted_but_not_yet_published": not_yet_published,
        "published_identities": sorted(
            identity for result in results for identity in result.published_identities
        ),
        "retracted_identities": retracted
        + [identity for result in results for identity in result.retracted_identities],
        "failures": failures,
        "results": [result.as_dict() for result in results],
    }


def _system_context(organization: Any) -> KnowledgeRequestContext:
    return KnowledgeRequestContext.from_system_principal(
        organization=organization,
        actor_id=f"system:{PUBLISHER_KEY}",
        permission_scope=(WRITE_PERMISSION,),
        purpose="reconcile accepted Brain pages into the serving store",
        request_id=f"{PUBLISHER_KEY}:{organization.id}",
        system_actor_reason=(
            "the publication reconciles pages a person already accepted; it "
            "confers no acceptance of its own"
        ),
    )


# --- the after-accept hook ---------------------------------------------------


def publish_after_accept(
    context: KnowledgeRequestContext,
    *,
    page: BrainPage | None = None,
    page_id: Any = None,
    using: str | None = None,
) -> dict[str, Any]:
    """Publish one just-accepted page; NEVER fail or roll back the acceptance.

    Called after ``brain_review.accept``'s transaction has committed. The
    organization's switch gates the work; the savepoint plus the catch mean a
    publish that raises leaves the acceptance decided and is reported by the next
    ``publish_brain_pages`` run, which derives "accepted but not yet published"
    from the accepted pages themselves.
    """

    alias = using or current_tenant_db_alias()
    organization_id = str(context.organization_id)
    try:
        with tenant_database_unit_if_unbound(organization_id, using=alias):
            if page is None:
                page = (
                    BrainPage.objects.for_organization(organization_id)
                    .filter(id=page_id)
                    .first()
                )
            if page is None:
                return {"status": "missing"}
            if not brain_publish_on_accept(page.organization):
                return {"status": "flag_off"}
            with transaction.atomic(using=alias):
                result = publish_brain_page(context, page, apply=True, using=alias)
            return result.as_dict()
    except Exception:  # noqa: BLE001 — acceptance is already decided and must stand
        logger.exception(
            "brain_publication_failed organization=%s page_id=%s",
            organization_id,
            page_id if page_id is not None else getattr(page, "id", None),
        )
        return {
            "status": "failed",
            "page_id": str(page_id if page_id is not None else getattr(page, "id", "")),
        }


def published_claims_for_page(
    organization_id: str, page: BrainPage
) -> list[AcceptedKnowledgeProjection]:
    """What this publisher currently serves for one page (read-only helper)."""

    alias = current_tenant_db_alias()
    with tenant_database_unit_if_unbound(organization_id, using=alias):
        return [
            projection
            for projection in _published_projections(
                organization_id, using=alias, page_key=page_identity(page)
            )
            if projection.status == AcceptedKnowledgeProjection.Status.ACTIVE
        ]


__all__ = [
    "AUTHORITY_KEY",
    "COMPILER_KEY",
    "EXCERPT_CHARS",
    "FLAG",
    "LEGACY_AUTHORITY_KEY",
    "OBJECT_TYPE_CLAIM",
    "OBJECT_TYPE_PAGE",
    "PROVIDER_KEY",
    "PUBLISHER_KEY",
    "PublicationClaim",
    "ReconcileResult",
    "SERVING_PAGE_TYPES",
    "brain_publish_on_accept",
    "claim_identity",
    "desired_claims",
    "is_serving_page",
    "organization_anchor",
    "page_claim_text",
    "page_excerpt",
    "page_identity",
    "publication_subject",
    "publish_after_accept",
    "publish_brain_page",
    "published_claims_for_page",
    "reconcile_organization",
    "register_brain_publication_contracts",
    "serving_page_types",
]
