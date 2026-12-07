"""Which outstanding Brain proposals a person should decide one at a time.

Mark's ruling of 2026-11-09 — "Hold risky pages; Accept all takes the rest" — amends D49
Q5, which said that Accept all keeps taking everything outstanding. Nothing in this
module accepts, dismisses or writes: :func:`hold_verdicts` answers, for each pending
proposal, whether it is one of five risky shapes, and the review queue and the
``brain_hold_report`` command show that answer. A person still decides every row,
including a held one; a hold is a warning in front of the queue, never a refusal, never
a decision and never a model's opinion — no model runs here.

The five modes reuse the vocabulary this codebase already records, rather than a new
heuristic set:

``contradicted``
    An incoming :class:`~.models.BrainLink` whose ``anchor_text`` is ``conflicts_with``,
    or a page whose own type is ``conflict``. ``conflicts_with`` is not one of the closed
    core predicates (``brain_ontology.CORE_PREDICATES``) and ``BrainLink``'s check
    constraint refuses it as one, so the relation lives in the anchor
    (``migration.bundle_curation.CONFLICT_ANCHOR``).
``duplicate``
    Another page of the same type whose punctuation-folded slug — or, with no slug twin,
    whose punctuation-folded title — equals this page's. This is deliberately WIDER than
    ``migration.bundle_curation.DEDUPLICATION_RULE`` (byte-identical body, equal claims,
    every other field equal): a hold is about risk, not about proving equality, so a twin
    that differs in content still waits for a person.

    WHICH copy waits is decided by the repository's one slug rule
    (``wiki_articles.canonical_slug``), not by age or by a list: of two punctuation twins
    the copy whose stored slug is not the canonical slug of its own title is the misfiled
    one, and the copy that is canonical stays decidable. A twin that a person already
    accepted holds its proposal regardless. When that cannot be told — no copy is
    canonical — every copy waits, because guessing which text is right is a person's call.
``entity_record``
    A record of a company, an account or a person, not knowledge. Two halves, both
    recorded elsewhere: a page whose type is a CRM entity kind (``account`` and
    ``company`` are ``brain_ontology.ONTOLOGY_KIND_ALIASES`` -> ``organization``;
    ``person`` is the contact kind ``BusinessType`` names), or a ``customer-proof`` page
    that is a blank contact scrape (``bundle_curation.BLANK_CUSTOMER_PROOF_RULE``) or
    that reads as an account or hierarchy record -- the readiness report's
    ``customer-proof``-scoped arm (``migration.level1_readiness``), which gates
    ``ENTITY_RECORD_MARKERS`` on ``of_type("customer-proof")`` and is what catches the five
    QA-twin leftovers.

    Two boundaries are stated rather than implied. ``user`` is NOT an entity record: it is
    the tenant's own staff, and the shipped bundle carries ten such pages. And folder is
    deliberately NOT used: measured on the packaged bundle, folder ``accounts`` holds
    ``open-question`` pages and folder ``companies`` holds ``competitor`` and
    ``company-description`` pages, so a folder is a filing label, not an entity marker.
``provenance_violating``
    A claim whose source does not resolve: its ``source_ref`` is the Brain-page pointer
    form the migration writes (``Brain page: <title> (as of <date>)``) and no page in
    this organization carries that title, or its ``source_revision_id`` names no revision
    in this organization. It cannot tell a replaced target from a current one; the point
    is a title that no longer exists.
``unconfirmed_identity``
    The page's ``confidence`` is ``unverified`` (the product's own
    ``models.CONFIDENCE_LEVELS`` word for "nobody confirmed this") AND its body carries
    the documented ``Sender identity:`` labelled field
    (``migration.level1_readiness.SENDER_IDENTITY``,
    ``docs/contracts/organization-knowledge/brain-level1-readiness.md``). Both halves are
    required: a bare marker substring is not an unconfirmed identity, and the label is the
    readiness report's own **heuristic** (it also accepts a leading ``from:``), so the
    reason names it as one and says "unverified", never "unconfirmed".

The policy is the organization's own data, ``Organization.settings["brain_hold_policy"]``:

.. code-block:: json

    {"schema_version": 1,
     "modes": {"contradicted": true, "duplicate": true, "entity_record": true,
               "provenance_violating": true, "unconfirmed_identity": true}}

An ABSENT policy turns every mode on — absence is the default, never "off". ONE rule
decides a present policy: a mode the policy does not name stays ON, and only an explicit
JSON ``false`` turns one off, because silence is not permission. A policy that
cannot be read (not an object, a ``schema_version`` this build does not know, no
``modes`` object, a mode this build does not know, or a value that is not a JSON
boolean) is CORRUPT, and a corrupt policy holds every outstanding row as
``policy_invalid`` with the defect named. That direction is deliberate: an older build
must never accept what a newer policy meant to hold, and a corrupt policy costs noise,
not lost work, because every held row is still decidable by a person.

Cost: one read of the organization's settings, one read of the conflict links, one read
of the folded duplicates over the pending page types, and at most two conditional reads
(the pointer titles, the backfill revision ids) that run only when a pending claim
carries that form. Nothing here reads the library itself: the duplicate read filters on
``page_type`` so the fold expression is evaluated over rows of those types only, and it
returns matches rather than a page set.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from django.db.models import CharField, F, Func, Q, Value
from django.db.models.functions import Lower

from .models import BrainClaim, BrainLink, BrainPage, BrainPageEdit, BrainPageRevision
from .services import KnowledgeRequestContext, KnowledgeServiceError
from .wiki_articles import canonical_slug

#: The closed mode vocabulary, in the order a row held for more than one reason reports.
HOLD_MODES: tuple[str, ...] = (
    "contradicted",
    "duplicate",
    "entity_record",
    "provenance_violating",
    "unconfirmed_identity",
)
#: The fail-closed mode: a policy this build cannot read holds everything.
POLICY_INVALID = "policy_invalid"
#: The organization setting that carries the policy; absent means every mode on.
POLICY_SETTING = "brain_hold_policy"
POLICY_SCHEMA_VERSION = 1
#: The relation a conflict page records. ``bundle_curation.CONFLICT_ANCHOR`` is the
#: authority; the literal is restated because importing that module loads the migration
#: package (yaml), and a test pins the two equal so a rename cannot silently stop the mode
#: matching. The anchor is where the relation lives, because ``BrainLink.predicate`` is
#: constrained to the closed core predicate list, which ``conflicts_with`` is not part of.
CONFLICT_ANCHOR = "conflicts_with"
#: Page types that ARE a CRM record rather than knowledge about the business. ``account``
#: and ``company`` are the ontology's own ``organization`` aliases; ``person`` is the
#: contact kind ``BusinessType`` names.
ENTITY_RECORD_PAGE_TYPES: frozenset[str] = frozenset({"account", "company", "person"})
#: The page type the migration filed account and hierarchy records under.
CUSTOMER_PROOF_TYPE = "customer-proof"
#: A folded slug or title shorter than this is never compared: punctuation-only titles all
#: fold to "", and two of them are not twins.
MIN_FOLD_CHARS = 4
#: A pointer the migration writes for a claim sourced from another Brain page.
BRAIN_PAGE_POINTER = re.compile(r"^\s*Brain pages?:\s*(?P<title>.+?)\s*\(as of [^)]*\)\s*$")
#: A verdict's reason is one plain sentence on a review card; the wire bound is enforced.
_REASON_MAX_CHARS = 240
#: A verdict's evidence is one line on a review card, so the wire bound is short too.
_EVIDENCE_MAX_CHARS = 300
_MISSING = object()


@dataclass(frozen=True)
class HoldPolicy:
    """Which modes this organization's policy turns on, or why it cannot be read."""

    modes: frozenset[str]
    defect: str = ""
    present: bool = False

    @property
    def invalid(self) -> bool:
        return bool(self.defect)

    @property
    def ordered_modes(self) -> tuple[str, ...]:
        return tuple(mode for mode in HOLD_MODES if mode in self.modes)


@dataclass(frozen=True)
class HoldVerdict:
    """One reason a proposal waits for a person instead of traveling with Accept all."""

    mode: str
    reason: str
    evidence: str

    def as_wire(self) -> dict[str, str]:
        return {"mode": self.mode, "reason": self.reason, "evidence": self.evidence}


def _invalid(defect: str) -> HoldPolicy:
    return HoldPolicy(frozenset(), defect=defect)


def policy_state(settings: object) -> HoldPolicy:
    """Read the hold policy from an organization's own ``settings`` mapping.

    Absent (no mapping, no key) is the default: every mode on. In a present policy a mode
    the policy does not name stays on — only an explicit ``false`` turns one off, so a
    partial policy can never silently disable a hold. Any other shape is corrupt and holds
    everything (:func:`hold_verdicts`).
    """

    raw = settings.get(POLICY_SETTING, _MISSING) if isinstance(settings, Mapping) else _MISSING
    if raw is _MISSING:
        return HoldPolicy(frozenset(HOLD_MODES))
    if not isinstance(raw, Mapping):
        return _invalid("the policy is not an object")
    version = raw.get("schema_version")
    if isinstance(version, bool) or version != POLICY_SCHEMA_VERSION:
        return _invalid(
            f"the policy's schema_version is {version!r}; this build reads "
            f"{POLICY_SCHEMA_VERSION}"
        )
    modes = raw.get("modes")
    if not isinstance(modes, Mapping):
        return _invalid("the policy carries no modes object")
    unknown = sorted(str(key) for key in modes if str(key) not in HOLD_MODES)
    if unknown:
        return _invalid(
            "the policy names a mode this build does not know: "
            + ", ".join(repr(key) for key in unknown)
        )
    malformed = sorted(str(key) for key, value in modes.items() if not isinstance(value, bool))
    if malformed:
        return _invalid(
            "a mode in the policy is not a boolean: " + ", ".join(repr(key) for key in malformed)
        )
    enabled = frozenset(mode for mode in HOLD_MODES if modes.get(mode, True) is True)
    return HoldPolicy(enabled, present=True)


def page_key(page_id: Any) -> str:
    return f"page:{page_id}"


def claim_key(claim_id: Any) -> str:
    return f"claim:{claim_id}"


def edit_key(edit_id: Any) -> str:
    return f"edit:{edit_id}"


def folded_key(text: object) -> str:
    """A slug or title with every non-alphanumeric removed, for the twin comparison."""

    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def _folded(field: str) -> Func:
    """The same fold in the database, so only matching rows come back."""

    return Func(
        Lower(F(field)),
        Value("[^a-z0-9]+"),
        Value(""),
        Value("g"),
        function="REGEXP_REPLACE",
        output_field=CharField(),
    )


@lru_cache(maxsize=1)
def _readiness_names() -> tuple[re.Pattern[str], re.Pattern[str]]:
    """The readiness report's own two regexes, imported when a hold first needs them.

    ``migration.level1_readiness`` imports the bundle loader (yaml plus pydantic), which a
    review-queue read has no other reason to load, so the import happens here on first use
    instead of at module import on every Brain request. The names are that module's, not
    copies: two rules for one question would drift.
    """

    from .migration.level1_readiness import ENTITY_RECORD_MARKERS, SENDER_IDENTITY

    return ENTITY_RECORD_MARKERS, SENDER_IDENTITY


def _say(text: object, limit: int = _REASON_MAX_CHARS) -> str:
    """A reason: one plain line, bounded, so a card cannot be pushed apart by it."""

    line = " ".join(str(text or "").split())
    if len(line) <= limit:
        return line
    head = line[:limit]
    boundary = head.rfind(" ")
    return f"{(head[:boundary] if boundary > limit // 2 else head).rstrip()}…"


def _shift(text: object, limit: int = _EVIDENCE_MAX_CHARS) -> str:
    line = " ".join(str(text or "").split())
    if len(line) <= limit:
        return line
    head = line[:limit]
    boundary = head.rfind(" ")
    return f"{(head[:boundary] if boundary > limit // 2 else head).rstrip()}…"


def blank_contact_scrape(body: object) -> bool:
    """A contact record captured with nothing in it, filed as customer proof.

    The same structural test ``migration.bundle_curation._blank_contact_scrape`` makes on
    a bundle page (``BLANK_CUSTOMER_PROOF_RULE``): the body is the reader's JSON document
    for a contact, and it carries no email, no preview and no content. It is repeated here
    over a stored body because importing that module loads the migration package; a test
    runs both on the same bodies so they cannot drift.
    """

    try:
        payload = json.loads(str(body or ""))
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, Mapping) or payload.get("page_type") != "contact":
        return False
    return (
        not payload.get("emails")
        and not payload.get("personal_emails")
        and not str(payload.get("markdown_preview") or "").strip()
        and not payload.get("content_length")
    )


@dataclass(frozen=True)
class _Row:
    """One pending proposal, normalized to what a mode asks of it."""

    key: str
    page: BrainPage
    title: str
    bodies: tuple[str, ...]
    claims: tuple[BrainClaim, ...]
    #: A page proposal is compared against other pages for a twin; a claim or an edit is
    #: not a new page, so the duplicate rule does not apply to it.
    compares_pages: bool


def _pending_claims(page: BrainPage) -> tuple[BrainClaim, ...]:
    return tuple(claim for claim in page.claims.all() if claim.status == BrainClaim.Status.PROPOSED)


def _rows(
    pages: Sequence[BrainPage],
    claims: Sequence[BrainClaim],
    edits: Sequence[BrainPageEdit],
) -> list[_Row]:
    rows: list[_Row] = []
    for page in pages:
        rows.append(
            _Row(
                key=page_key(page.id),
                page=page,
                title=page.title,
                bodies=(page.body,),
                claims=_pending_claims(page),
                compares_pages=True,
            )
        )
    for claim in claims:
        page = claim.page
        rows.append(
            _Row(
                key=claim_key(claim.id),
                page=page,
                title=page.title,
                bodies=(claim.text, page.body),
                claims=(claim,),
                compares_pages=False,
            )
        )
    for edit in edits:
        page = edit.page
        rows.append(
            _Row(
                key=edit_key(edit.id),
                page=page,
                title=edit.title,
                bodies=(edit.title, edit.body, page.body),
                claims=_pending_claims(page),
                compares_pages=False,
            )
        )
    return rows


def _settings(context: KnowledgeRequestContext, *, using: str) -> object:
    from users.models import Organization

    row = (
        Organization.objects.using(using)
        .filter(id=context.organization_id)
        .values_list("settings")
        .first()
    )
    if row is None:
        raise KnowledgeServiceError("the organization this proposal belongs to could not be read")
    return row[0]


def read_policy(context: KnowledgeRequestContext, *, using: str) -> HoldPolicy:
    """This organization's hold policy, read from its own row inside the caller's bind."""

    return policy_state(_settings(context, using=using))


def _conflict_sources(
    context: KnowledgeRequestContext, *, using: str, page_ids: set[Any]
) -> dict[Any, str]:
    """The slug of one conflict page linking each target, for the pages that have one."""

    if not page_ids:
        return {}
    rows = (
        BrainLink.objects.using(using)
        .for_organization(context.organization_id)
        .filter(target_page_id__in=page_ids, anchor_text=CONFLICT_ANCHOR)
        .order_by("source_page__slug")
        .values_list("target_page_id", "source_page__slug")
    )
    found: dict[Any, str] = {}
    for target_id, source_slug in rows:
        found.setdefault(target_id, str(source_slug))
    return found


@dataclass(frozen=True)
class _Twin:
    slug: str
    folded_slug: str
    folded_title: str
    canonical: bool
    accepted: bool
    #: Why this copy waits, in words the card can use: it is the misfiled one, or both
    #: copies carry a legitimate slug and only a person can say which name is right.
    why: str = ""


def _twins(
    context: KnowledgeRequestContext, *, using: str, subjects: Sequence[_Row]
) -> dict[str, _Twin]:
    """For each page proposal whose identity folds equal to another page's, that twin.

    The comparison is punctuation-insensitive and same-type, over the type's own stored
    slugs and titles (folded in the database, so only matching rows come back), and a
    folded key shorter than ``MIN_FOLD_CHARS`` is never compared. The twin reported is the
    one that decides the verdict: an accepted twin first, then a twin that is canonical
    when this proposal is not, then any twin when this proposal is the canonical copy.
    """

    types = sorted({row.page.page_type for row in subjects})
    slugs = sorted(
        {folded for row in subjects if len(folded := folded_key(row.page.slug)) >= MIN_FOLD_CHARS}
    )
    titles = sorted(
        {folded for row in subjects if len(folded := folded_key(row.title)) >= MIN_FOLD_CHARS}
    )
    if not types or not (slugs or titles):
        return {}
    condition = Q()
    if slugs:
        condition |= Q(folded_slug__in=slugs)
    if titles:
        condition |= Q(folded_title__in=titles)
    rows = (
        BrainPage.objects.using(using)
        .for_organization(context.organization_id)
        .filter(page_type__in=types)
        .annotate(folded_slug=_folded("slug"), folded_title=_folded("title"))
        .filter(condition)
        .values_list("id", "page_type", "slug", "title", "status", "folded_slug", "folded_title")
    )
    by_type: dict[str, list[tuple[Any, _Twin]]] = {}
    for page_id, page_type, slug, title, status, folded_slug, folded_title in rows:
        by_type.setdefault(page_type, []).append(
            (
                page_id,
                _Twin(
                    slug=str(slug),
                    folded_slug=str(folded_slug or ""),
                    folded_title=str(folded_title or ""),
                    canonical=str(slug) == canonical_slug(str(title)),
                    accepted=status == BrainPage.Status.ACCEPTED,
                ),
            )
        )
    found: dict[str, _Twin] = {}
    for row in subjects:
        page = row.page
        slug_fold = folded_key(page.slug)
        title_fold = folded_key(row.title)
        twins = [
            twin
            for page_id, twin in by_type.get(page.page_type, ())
            if page_id != page.id
            and (
                (
                    len(slug_fold) >= MIN_FOLD_CHARS
                    and twin.folded_slug
                    and twin.folded_slug == slug_fold
                )
                or (
                    len(title_fold) >= MIN_FOLD_CHARS
                    and twin.folded_title
                    and twin.folded_title == title_fold
                )
            )
        ]
        if not twins:
            continue
        # The copy that waits: a proposal beside a twin a person accepted; a proposal that
        # is not the canonical slug of its own title while a twin is; every copy when no
        # copy is canonical. A canonical proposal whose twins are misfiled stays decidable.
        subject_canonical = page.slug == canonical_slug(page.title)
        # Hold when a copy a person accepted exists, when this copy is the misfiled one
        # (its slug is not the canonical slug of its own title), or when every copy is
        # canonical — two legitimate slugs that fold together, which is a person's call.
        decides = (
            any(twin.accepted for twin in twins)
            or not subject_canonical
            or all(twin.canonical for twin in twins)
        )
        if not decides:
            continue
        why = (
            "this copy's slug is not the canonical slug of its own title"
            if not subject_canonical
            else "both copies' slugs are the canonical slug of their own titles, so only a person can say which name is right"
        )
        accepted = next((twin for twin in twins if twin.accepted), None)
        canonical = next((twin for twin in twins if twin.canonical), None)
        chosen = accepted or canonical or twins[0]
        found[row.key] = _Twin(
            slug=chosen.slug,
            folded_slug=chosen.folded_slug,
            folded_title=chosen.folded_title,
            canonical=chosen.canonical,
            accepted=chosen.accepted,
            why=why,
        )
    return found


def _provenance_gaps(
    context: KnowledgeRequestContext, *, using: str, rows: Sequence[_Row]
) -> dict[str, str]:
    """The rows one of whose claims records a source that does not resolve."""

    org = context.organization_id
    pointers: dict[str, list[str]] = {}
    revisions: dict[Any, list[str]] = {}
    for row in rows:
        # Keyed by the ROW: a page proposal carries its pending claims, so a claim whose
        # source does not resolve holds the page it would be accepted with.
        for claim in row.claims:
            match = BRAIN_PAGE_POINTER.match(str(claim.source_ref or ""))
            if match is not None:
                pointers.setdefault(match.group("title").strip(), []).append(row.key)
            if claim.source_revision_id is not None:
                revisions.setdefault(claim.source_revision_id, []).append(row.key)
    gaps: dict[str, str] = {}
    if pointers:
        known = set(
            BrainPage.objects.using(using)
            .for_organization(org)
            .filter(title__in=sorted(pointers))
            .values_list("title", flat=True)
        )
        for title, keys in pointers.items():
            if title in known:
                continue
            for key in keys:
                gaps.setdefault(key, f'a Brain-page source names "{title}", which no page carries')
    if revisions:
        known_ids = set(
            BrainPageRevision.objects.using(using)
            .for_organization(org)
            .filter(id__in=list(revisions))
            .values_list("id", flat=True)
        )
        for revision_id, keys in revisions.items():
            if revision_id in known_ids:
                continue
            for key in keys:
                gaps.setdefault(
                    key,
                    f"a claim was backfilled from revision {revision_id}, which this "
                    "organization does not hold",
                )
    return gaps


def _policy_verdict(policy: HoldPolicy) -> HoldVerdict:
    return HoldVerdict(
        mode=POLICY_INVALID,
        reason=_say(
            "The hold policy for this organization cannot be read, so nothing is accepted "
            "on its behalf until a person fixes it."
        ),
        evidence=_shift(policy.defect),
    )


def _row_verdict(
    row: _Row,
    *,
    policy: HoldPolicy,
    conflicts: Mapping[Any, str],
    twins: Mapping[str, _Twin],
    provenance: Mapping[str, str],
    markers: tuple[re.Pattern[str], re.Pattern[str]] | None,
) -> HoldVerdict | None:
    page = row.page
    key = row.key
    # The modes are asked in the ruling's own order, so a row held for more than one
    # reason reports the first one and the counts are rows, not reasons.
    if "contradicted" in policy.modes:
        if page.page_type == BrainPage.PageType.CONFLICT:
            return HoldVerdict(
                mode="contradicted",
                reason=_say(
                    "This page records a disagreement between other pages, so a person "
                    "reads it before it lands."
                ),
                evidence=f"page type is {page.page_type}",
            )
        conflict_slug = conflicts.get(page.id)
        if conflict_slug:
            return HoldVerdict(
                mode="contradicted",
                reason=_say(
                    f"A page in the Brain records a disagreement with this one ({conflict_slug})."
                ),
                evidence=f"{conflict_slug} links conflicts_with this page",
            )
    if "duplicate" in policy.modes:
        twin = twins.get(key)
        if twin is not None:
            return HoldVerdict(
                mode="duplicate",
                reason=_say(
                    "Another page of the same type carries the same name up to punctuation, "
                    f"so accepting both would keep two copies — {twin.why}. A person decides "
                    "which one stays."
                ),
                evidence=f"twin page {twin.slug} (same type, punctuation-folded name equal)",
            )
    if "entity_record" in policy.modes:
        if page.page_type in ENTITY_RECORD_PAGE_TYPES:
            return HoldVerdict(
                mode="entity_record",
                reason=_say(
                    "This is a company, account or contact record rather than knowledge "
                    "about the business, so it belongs in the CRM and not in the Brain."
                ),
                evidence=f"page type is {page.page_type}",
            )
        if page.page_type == CUSTOMER_PROOF_TYPE and markers is not None:
            entity_markers, _sender = markers
            if blank_contact_scrape(page.body):
                return HoldVerdict(
                    mode="entity_record",
                    reason=_say(
                        "This is a contact record captured with nothing in it, filed as "
                        "customer proof — a record, not proof."
                    ),
                    evidence="body is a blank contact scrape (no email, no preview, no content)",
                )
            match = entity_markers.search(page.body)
            if match is not None:
                return HoldVerdict(
                    mode="entity_record",
                    reason=_say(
                        "This reads as an account or hierarchy record rather than proof, so "
                        "it is a record and not knowledge (a heuristic; the reason names it)."
                    ),
                    evidence=_shift(f'body says "{match.group(0)}"'),
                )
    if "provenance_violating" in policy.modes:
        gap = provenance.get(key)
        if gap:
            return HoldVerdict(
                mode="provenance_violating",
                reason=_say(
                    "A fact here cites a source that does not resolve in this organization."
                ),
                evidence=_shift(gap),
            )
    if "unconfirmed_identity" in policy.modes and page.confidence == "unverified":
        if markers is not None:
            _entity, sender_identity = markers
            for body in row.bodies:
                for line in str(body or "").splitlines():
                    if sender_identity.match(line):
                        return HoldVerdict(
                            mode="unconfirmed_identity",
                            reason=_say(
                                "Its own confidence is unverified and its body carries a "
                                "sender-identity label, so nobody has confirmed who it is "
                                "(a heuristic: the label is matched by shape)."
                            ),
                            evidence=_shift(line),
                        )
    return None


def hold_verdicts(
    context: KnowledgeRequestContext,
    *,
    using: str,
    pages: Sequence[BrainPage] = (),
    claims: Sequence[BrainClaim] = (),
    edits: Sequence[BrainPageEdit] = (),
    policy: HoldPolicy | None = None,
) -> dict[str, HoldVerdict]:
    """The hold verdict of every given proposal, keyed ``page:``/``claim:``/``edit:``.

    The caller supplies the rows it already loaded, so nothing here decides WHICH rows are
    outstanding — that is :func:`~.brain_review.review_queue`'s and
    ``brain_review.outstanding_proposals``'s job, and the two cannot disagree about it.
    """

    rows = _rows(pages, claims, edits)
    if not rows:
        return {}
    if policy is None:
        policy = read_policy(context, using=using)
    if policy.invalid:
        verdict = _policy_verdict(policy)
        return {row.key: verdict for row in rows}
    if not policy.modes:
        return {}
    page_ids = {row.page.id for row in rows}
    conflicts = (
        _conflict_sources(context, using=using, page_ids=page_ids)
        if "contradicted" in policy.modes
        else {}
    )
    subjects = [row for row in rows if row.compares_pages]
    twins = (
        _twins(context, using=using, subjects=subjects)
        if "duplicate" in policy.modes and subjects
        else {}
    )
    provenance = (
        _provenance_gaps(context, using=using, rows=rows)
        if "provenance_violating" in policy.modes
        else {}
    )
    markers = (
        _readiness_names() if {"entity_record", "unconfirmed_identity"} & policy.modes else None
    )
    verdicts: dict[str, HoldVerdict] = {}
    for row in rows:
        verdict = _row_verdict(
            row,
            policy=policy,
            conflicts=conflicts,
            twins=twins,
            provenance=provenance,
            markers=markers,
        )
        if verdict is not None:
            verdicts[row.key] = verdict
    return verdicts


__all__ = [
    "CONFLICT_ANCHOR",
    "ENTITY_RECORD_PAGE_TYPES",
    "HOLD_MODES",
    "MIN_FOLD_CHARS",
    "POLICY_INVALID",
    "POLICY_SETTING",
    "HoldPolicy",
    "HoldVerdict",
    "blank_contact_scrape",
    "claim_key",
    "edit_key",
    "folded_key",
    "hold_verdicts",
    "page_key",
    "policy_state",
    "read_policy",
]
