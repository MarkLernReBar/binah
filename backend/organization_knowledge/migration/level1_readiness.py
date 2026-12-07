"""Level 1 readiness for a Brain bundle: the scoreboard the content slices move.

WHAT THIS ANSWERS
-----------------
``Brain-Baseline-Spec-rev37``, "Minimum viable Brain", lists nine things a Context Profile
must have before it can run: a company-description per brand with sender identity; a
guardrail carrying the claims the client must never make plus compliance wording;
voice-and-rules; the allowed CTA types; icp and segment with fit rules and disqualifiers;
at least one persona; positioning; at least one approved proof point (or a page that says
there is none, and to use a discovery CTA instead); and a competitor page for every main
direct rival that says how the client may talk about it. This module reads one
``brain-bundle@1`` document and answers that question one row at a time, each row carrying
the reason a reader can act on.

REPORT ONLY
-----------
It reads data and returns a report. It opens no database, writes nothing, accepts nothing,
and never re-exports anything. Every page in a bundle loads as a proposal
(:mod:`organization_knowledge.brain_bundle`), so the ``accepted`` gate below is
informational in a bundle: the *content* verdict is what a slice moves. Scoring a live
organization's accepted pages is a later slice; this module scores a file.

THE THREE GATES ARE NOT THE VERDICT
-----------------------------------
The Spec also says every Level 1 page is accepted, cited and fresh. Each row reports those
three gates per page (:class:`PageGate`) beside the content verdict, because they answer a
different question. Freshness is the strict reading: a page is fresh only when it is accepted
*and* ``last_verified`` plus ``review_ttl`` is present *and* today is not later than that sum
(the Spec's stale rule). A date on a proposed page is an import stamp, not a verification, so
:attr:`PageGate.stamped_not_verified` reports it and it does not count as fresh.

RULES STAY WITH THEIR OWNER
---------------------------
The Brain never owns a rule an engine enforces (suppression, contact eligibility, cooldown,
bounce, enrollment gates, email-evidence gates, send limits, pricing rules). A guardrail may
hold at most a read-only pointer to the rule's owner. The pointer is defined structurally,
never by prose: a ``source_refs`` entry with ``link_type: rule_owner`` that names the owner
in ``path`` or ``target`` and names the rule it points at in ``rule``. A guardrail that
restates an enforced rule without that entry is a Brain copy and fails.

WHAT A COPY IS, AND WHAT A CLIENT'S TABLE CANNOT SEE
----------------------------------------------------
A *copy* is a page that carries the words the client's own copy of that rule used. Those
words are data, not vocabulary: ``fixtures/<client>/bundle_curation.yaml`` records them per
rule as ``restated_as``, the phrases the migration's copy was written in, and the merge gate
reads the same table. Nothing in this module names a rule family, an engine or a client. The
cost is named rather than hidden: a rule the client's table does not record cannot be
matched, and a paraphrase in words the table does not record is not caught. The table is
where a new wording is added, and the guardrail row says how large the table it ran against
was, so an empty result is never read as a clean pass.

A ``[[wikilink]]`` is never an escape. One pointer page can name every rule, so a link to it
would excuse a restatement of anything; the Spec's pointer is the ``rule_owner`` entry above,
and a page is exempt for rule R only through an entry that carries ``rule: R``. The merge gate
is stricter still: it fails a page that carries a recorded phrase at all, pointer or not,
because a pointer *and* a copy is not "at most a pointer". This report shows the Spec's
reading, so the two verdicts may differ, and the test that pins that difference says why.

WHAT IS A HEURISTIC
-------------------
Eight questions need prose to answer, and every one of them is a named vocabulary marked as a
heuristic in its own reason text, so a reader knows what kind of answer they are reading:

* does a page state the allowed CTA types as a governed list -- :data:`CTA_TITLE` on the
  title plus :data:`CTA_ASK` and :data:`CTA_BOUND` on one enumerated list item;
* does a guardrail state a claim limit -- :data:`CLAIM_LIMIT_MARKERS`;
* does a guardrail carry compliance wording -- :data:`COMPLIANCE_MARKERS`;
* does a competitor page *say how to talk about* that rival -- :data:`TALK_GUIDANCE_MARKERS`;
* does an ICP body carry internal scoring language -- :data:`INTERNAL_SCORING_MARKERS`;
* is a company-description about the client rather than the vendor engagement --
  :data:`ENGAGEMENT_MARKERS`;
* does a positioning page make a differentiator statement -- :data:`DIFFERENTIATOR_MARKERS`;
* is a page the Spec's "no proof, use a discovery CTA" note -- :data:`NO_PROOF_NOTE`.

Three more readings are heuristic and named where they live: whether a proof page is an account
or hierarchy record (:data:`ENTITY_RECORD_MARKERS`), whether a ``tech-stack`` page is really a
call transcript (:func:`_is_call_source`), and whether a ``goal-metric`` page is the Tier 0
summary (:func:`_is_tier0_goal_metric`).

Everything else here is structural: page types, page slugs and titles, ``source_refs``
entries, ``status``, ``last_verified``/``review_ttl``, ``facets``, the client's recorded
``restated_as`` phrases, and labelled fields (``Must:``, ``Exclude:``, ``Sender identity:``,
``Allowed CTA types:``).

CLIENT DATA IS DATA
-------------------
What is true of one client - which rivals are direct, which are in a segment the client does
not target, which roles its ICP names, which brands it sells under - lives in
``fixtures/<client>/level1_readiness.yaml`` and is read through
:func:`~organization_knowledge.migration.client_data.load_client_fixture`. A client with no
such file gets the generic checks plus a ``client-data`` row that fails; it is never given
another client's rivals and never a silent PASS.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping

from ..brain_bundle import BrainBundle, BundlePage, parse_bundle
from . import bundle_curation
from .client_data import ClientFixtureError, load_client_fixture

PASS = "PASS"
FAIL = "FAIL"

#: Level 1 is asked once per organization and once per Context Profile. A bundle carries one
#: profile, so the profile rows are scored over the bundle's own icp/segment pages.
ORG = "org"
PROFILE = "profile"

#: The two fields a ``source_refs`` entry carries when the page is a read-only pointer to the
#: engine that owns a rule. This is the structural test; the body is never consulted. W1
#: writes ``{kind: engine_rule_owner, link_type: rule_owner, rule: <rule-id>, path: <owner>}``,
#: and the owner is the ``path`` (the ``rule`` id names which rule that owner enforces).
OWNER_POINTER_KIND = "engine_rule_owner"
OWNER_POINTER_LINK_TYPE = "rule_owner"

CLIENT_DATA_FIXTURE = "level1_readiness"

#: A claim limit: what the agent must never say. **Heuristic**: an imperative ("never
#: fabricate", "must not claim") or a labelled section ("Claims we will not make:") -- the
#: shapes a client's own guardrail uses, not a parse of the statement.
CLAIM_LIMIT_MARKERS = re.compile(
    r"never (?:fabricate|claim|say|state|use|make|include|invent|promise)"
    r"|must not claim|do not claim|cannot claim|must never claim|banned (?:word|phrase)"
    r"|^\s*(?:\*\*)?(?:claims?\s+(?:we|the agent)\s+(?:will|must|do)\s+not\s+(?:make|say|claim)"
    r"|claim limits?)(?:\*\*)?\s*:",
    re.IGNORECASE | re.MULTILINE,
)

#: Compliance wording a guardrail has to carry: a legal or regulatory limit on the message
#: itself, or the regime it answers to. **Heuristic**: the marker is a word, so a process note
#: that merely says "reviewed by legal" also matches -- it is not a parse of the wording, and
#: the reason text says so.
COMPLIANCE_MARKERS = re.compile(
    r"unsubscribe|can-?spam|tcpa|ftc|gdpr|ccpa|casl|consent|opt-out|opt out|solicitation"
    r"|state law|legal review|reviewed by (?:legal|counsel)|attorney",
    re.IGNORECASE,
)

#: Internal scoring and internal tooling language that must not appear in the
#: customer-facing ICP body, because an agent could quote it to a prospect. **Heuristic**.
INTERNAL_SCORING_MARKERS = re.compile(
    r"confidence\s*(?:>=|<=|>|<|≥|≤)\s*\d+(?:\.\d+)?|threshold|\bscore\b|scoring|"
    r"territory map|sfr proxy|\btam\b|hubspot|crm_scoring|internal_pipeline|snowflake|outbound_runner",
    re.IGNORECASE,
)

#: How a competitor page may talk about that rival. **Heuristic**: this is a vocabulary of
#: the shapes the guidance takes, not a parse of it.
TALK_GUIDANCE_MARKERS = re.compile(
    r"how (?:we|to) talk|may say|may not say|never say|do not say|do not praise|"
    r"do not disparage|position(?:ing)? against|talk(?:ing)? (?:track|point)|"
    r"when they mention|when a prospect mentions|battle ?card",
    re.IGNORECASE,
)

#: The catalog stub a competitor page degenerates to when the migration only captured the
#: competitor's category ("Property management software vendor."). A page that opens with it
#: says nothing about how the client may talk about that rival.
STUB_COMPETITOR = re.compile(
    r"^\s*property management software (?:vendor|provider|company)\b", re.IGNORECASE
)

#: An account or hierarchy record, not customer proof: what the entity is in a dataset, how
#: its parent resolves, how many records compete. **Heuristic**.
ENTITY_RECORD_MARKERS = re.compile(
    r"franchise network|parent-child|parent child|org hierarchy|hierarchy|dataset|"
    r"\btam\b|clusters?|contact count|records? exist|rolls? up|tagged as",
    re.IGNORECASE,
)

#: A labelled CTA list. The allowed CTA types are a governed list, so a page states them as
#: one; a sentence that says CTAs should be short is not a list of allowed types.
CTA_LABEL = re.compile(r"^\s*(?:allowed\s+)?cta(?:\s+types?)?\s*:", re.IGNORECASE | re.MULTILINE)

#: A governed CTA list stated as prose rather than as a labelled line. **Heuristic**: a client
#: may file "the allowed CTA types" as a list of steps with the ask each one may make ("Phase
#: 2, steps 8 to 14: a 15-minute ask is allowed in writing") instead of a labelled block. The
#: title is the structural half -- it has to name the allowed CTA types, so a body that merely
#: mentions CTAs is never enough -- and the enumerated item is the other half, because a prose
#: mention of CTAs is not a list. Only the two page types a rule is filed under count.
CTA_TITLE = re.compile(r"\ballowed\s+cta\s+types?\b|\bcta\s+types?\b", re.IGNORECASE)
CTA_PAGE_TYPES: tuple[str, ...] = ("voice-and-rules", "guardrail")
CTA_LIST_ITEM = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+(\S.*)$", re.MULTILINE)
CTA_ASK = re.compile(r"\b(?:cta|ask)s?\b", re.IGNORECASE)
#: A bound on the ask -- the words a limit is stated in, never an enumerator like "allowed".
#: The title already carries "allowed", so a list item that only says an ask is permitted is
#: an ask with no stated bound and is not a limit.
CTA_BOUND = re.compile(
    r"low-friction|soft|no meeting|not ask|never ask|minutes?|ceiling|no larger|"
    r"largest|smallest",
    re.IGNORECASE,
)

#: A labelled sender identity. The Spec asks for the identity an agent signs as, so it is
#: either a labelled line or the structured facet of the same name. A client writes the label
#: with a qualifier ("Sender identity for that outbound: ..."), so the label is followed by a
#: short run before the colon rather than by the colon itself. **Heuristic**.
SENDER_IDENTITY = re.compile(
    r"^\s*(?:sender identity|signed by|signs as|sends as|from)\b[^:\n]{0,40}:",
    re.IGNORECASE | re.MULTILINE,
)

#: A page that is about the vendor engagement rather than the client's own business: the
#: migration's stakeholder bookkeeping and "we run outbound with <vendor>" facts.
#: **Heuristic**: a page is read as engagement-scoped by this vocabulary, so the reason text
#: says so.
ENGAGEMENT_MARKERS = re.compile(
    r"^\s*stakeholders?\s*:|binah|the platform\b|engagement", re.IGNORECASE | re.MULTILINE
)

#: Fit rules and disqualifiers, as the labelled sections a customer-facing ICP carries.
FIT_MARKERS = re.compile(
    r"^\s*(?:\*\*)?(?:must|qualifies when|fit|fits|strong signals)(?:\*\*)?\s*:",
    re.IGNORECASE | re.MULTILINE,
)
DISQUALIFIER_MARKERS = re.compile(
    r"^\s*(?:\*\*)?(?:exclude|excludes|disqualif\w*|do not target|not a fit)(?:\*\*)?\s*:",
    re.IGNORECASE | re.MULTILINE,
)

#: A differentiator statement. **Heuristic**: a differentiator is found by the shapes one
#: takes ("differentiat", "unlike", "replaces fragmented"), and the reason text says so.
DIFFERENTIATOR_MARKERS = re.compile(
    r"differentiat|unlike|whereas|instead of|better than|unique|advantage|"
    r"replaces? fragmented|wins? because|stands? out",
    re.IGNORECASE,
)
#: The Spec's alternative to a proof point is a page *saying* there is none and naming the
#: fallback. **Heuristic**, and page-level: the statement and the fallback are two halves of
#: one page, not necessarily of one sentence -- the escape page states the absence, then names
#: the fallback for a draft that needs proof.
NO_PROOF_STATEMENT = re.compile(
    r"\bno (?:approved )?(?:proof|case stud(?:y|ies)|customer (?:proof|reference|results?))\b",
    re.IGNORECASE,
)
DISCOVERY_CTA = re.compile(r"\b(?:discovery|intro call|cta|next step)\b", re.IGNORECASE)

#: The competitors row's label, named once so the two call sites cannot drift apart.
COMPETITORS_LABEL = "competitor page per direct rival + how to talk"

#: The page types the Spec loads on every run ("Context by moment", Tier 0). Their combined
#: size is what an org pays on every agent run.
TIER0_PAGE_TYPES: tuple[str, ...] = (
    "guardrail",
    "goal-metric",
    "voice-and-rules",
    "company-description",
    "positioning",
    "icp",
)

#: The Tier 0 token cap Mark ruled (ADR-49 Q4), and the divisor used to approximate tokens
#: from characters. Four characters per token is the usual English planning figure; the
#: report calls the result an estimate because it is one.
TIER0_TOKEN_CAP = 4000
TIER0_CHARS_PER_TOKEN = 4

#: A goal-metric page that is the Tier 0 summary rather than one dated operational reading
#: (ADR-49 Q3: one summary page in the core, the dated pages load on demand). **Heuristic**:
#: the catalog has no "summary" flag, so a page is recognised by a `tier: 0` facet or a
#: labelled Tier 0 heading.
TIER0_FLAG = re.compile(r"^\s*(?:\*\*)?tier[\s_-]*0(?:\*\*)?\s*:", re.IGNORECASE | re.MULTILINE)

_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_NAME_KEY = re.compile(r"[^a-z0-9]+")


class ReadinessError(ValueError):
    """A client data file is malformed, or a document does not belong to the given client."""


@dataclass(frozen=True)
class ClientLevel1Data:
    """What is true of one client and is not derivable from its pages."""

    client: str
    brands: tuple[str, ...]
    direct_competitors: tuple[str, ...]
    multifamily_not_target: tuple[str, ...]
    icp_roles: tuple[str, ...]


@dataclass(frozen=True)
class EnforcedRestatement:
    """One phrase the client's own copy of an engine-enforced rule used, and whose rule it is.

    ``rule`` is the id the client's curation gives the rule, so a pointer can be matched to the
    restatement it excuses; ``phrase`` is the words the copy was written in, and it is the only
    thing that tells a copy from a mention.
    """

    rule: str
    phrase: str


@dataclass(frozen=True)
class PageGate:
    """The Spec's three per-page gates, reported beside a row's content verdict.

    ``fresh`` is the strict reading: a page is fresh only when it is **accepted** and its
    ``last_verified`` plus ``review_ttl`` is present and not past. A date on a proposed page is
    an import stamp, not a verification, so it is reported as ``stamped_not_verified`` (the
    runbook's words) and does not count as fresh. ``verified`` is the dating alone, which is
    what tells a reader that only acceptance is missing.
    """

    slug: str
    page_type: str
    accepted: bool
    cited: bool
    verified: bool
    fresh: bool
    stale: bool
    stamped_not_verified: bool


@dataclass(frozen=True)
class ReadinessRow:
    """One Level 1 item: its verdict, its reasons, and the pages it was scored over."""

    item: str
    label: str
    scope: str
    verdict: str
    reasons: tuple[str, ...]
    pages: tuple[PageGate, ...]

    @property
    def passed(self) -> bool:
        return self.verdict == PASS


@dataclass(frozen=True)
class Tier0Budget:
    """The always-loaded core's size against the cap Mark ruled (ADR-49 Q4).

    ``characters`` counts a page's title and body, which is what a run loads: the rest of a
    bundle page is metadata a load does not put in context. ``estimated_tokens`` is
    ``characters`` over :data:`TIER0_CHARS_PER_TOKEN`, and it is named an estimate because
    it is one. ``pages`` is the core as a run would load it: when a goal-metric summary page
    exists the dated goal-metric pages are not in the core (ADR-49 Q3), and without one they
    all are.
    """

    page_types: tuple[str, ...]
    pages: int
    characters: int
    estimated_tokens: int
    token_cap: int
    goal_metric_pages: int
    goal_metric_summary_pages: tuple[str, ...]

    @property
    def within_cap(self) -> bool:
        return self.estimated_tokens <= self.token_cap


@dataclass(frozen=True)
class CrossCutting:
    """Counts that hold across the whole bundle, whatever the rows say.

    ``engine_rule_copies`` names each page that states an engine-enforced rule as its own,
    once, and ``engine_rule_copy_findings`` says why: one ``(slug, "<rule>: <phrase>")`` entry
    per page and rule, ordered by page and then rule id, so a page that carries two rules'
    words reports both and a page that carries one rule twice reports it once.
    ``engine_rule_restatement_rules`` is the table the check actually ran against, because an
    empty count is only good news when there was something to check.
    """

    page_count: int
    pages_without_citation: tuple[str, ...]
    pages_without_freshness: tuple[str, ...]
    pages_stale: tuple[str, ...]
    pages_stamped_not_verified: tuple[str, ...]
    engine_rule_copies: tuple[str, ...]
    engine_rule_copy_findings: tuple[tuple[str, str], ...]
    engine_rule_restatement_rules: tuple[str, ...]
    call_source_tech_stack: tuple[str, ...]
    entity_evidence_pages: tuple[str, ...]
    tier0: Tier0Budget


@dataclass(frozen=True)
class ReadinessReport:
    """The whole answer for one bundle: nine rows plus cross-cutting counts."""

    client: str
    digest: str
    page_count: int
    link_count: int
    claim_count: int
    rows: tuple[ReadinessRow, ...]
    cross_cutting: CrossCutting
    client_data_present: bool

    @property
    def failed_items(self) -> tuple[str, ...]:
        return tuple(row.item for row in self.rows if not row.passed)


def load_client_level1_data(client: str) -> ClientLevel1Data | None:
    """The client's Level 1 data file, or ``None`` when it has none."""

    try:
        raw = load_client_fixture(client, CLIENT_DATA_FIXTURE)
    except ClientFixtureError as exc:
        raise ReadinessError(str(exc)) from exc
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ReadinessError(f"{CLIENT_DATA_FIXTURE}.yaml for {client!r} must be a mapping")

    def names(key: str) -> tuple[str, ...]:
        value = raw.get(key)
        if not isinstance(value, list) or not value:
            raise ReadinessError(
                f"{CLIENT_DATA_FIXTURE}.yaml for {client!r} must list {key!r} as a non-empty list"
            )
        entries = tuple(str(entry or "").strip() for entry in value)
        if any(not entry for entry in entries):
            raise ReadinessError(
                f"{CLIENT_DATA_FIXTURE}.yaml for {client!r} has a blank entry in {key!r}"
            )
        return entries

    declared = str(raw.get("client") or client).strip()
    if declared != client:
        raise ReadinessError(
            f"{CLIENT_DATA_FIXTURE}.yaml names client {declared!r}, not {client!r}"
        )
    data = ClientLevel1Data(
        client=client,
        brands=names("brands"),
        direct_competitors=names("direct_competitors"),
        multifamily_not_target=names("multifamily_not_target"),
        icp_roles=names("icp_roles"),
    )
    overlap = {_name_key(entry) for entry in data.direct_competitors} & {
        _name_key(entry) for entry in data.multifamily_not_target
    }
    if overlap:
        raise ReadinessError(
            f"{CLIENT_DATA_FIXTURE}.yaml for {client!r} lists {sorted(overlap)} as both a "
            "direct rival and a segment the client does not target"
        )
    return data


def load_enforced_restatements(client: str) -> tuple[EnforcedRestatement, ...]:
    """Every phrase this client's own copy of an engine-enforced rule used, with its rule.

    The table is the client's, not this module's: ``bundle_curation.enforced_rules`` validates
    ``fixtures/<client>/bundle_curation.yaml`` and returns ``{rule: {owners, restated_as}}``,
    and only the phrases matter here. A client with no file records nothing, which the report
    says out loud; a file that exists and is malformed is an error rather than an empty table,
    because "records nothing" and "could not be read" are different answers and the second
    must never score as a clean pass.
    """

    try:
        rules = bundle_curation.enforced_rules(client)
    except bundle_curation.BundleCurationError as exc:
        raise ReadinessError(str(exc)) from exc
    return tuple(
        EnforcedRestatement(rule=str(rule), phrase=phrase)
        for rule, spec in rules.items()
        for phrase in spec.get("restated_as") or ()
    )


def score_bundle(
    document: Mapping[str, Any] | BrainBundle,
    *,
    client: str,
    today: date | None = None,
) -> ReadinessReport:
    """Score one bundle document against Spec Level 1. Reads only; writes nothing."""

    bundle = document if isinstance(document, BrainBundle) else parse_bundle(document)
    if bundle.client != client:
        raise ReadinessError(
            f"the bundle names client {bundle.client!r} but readiness was asked for {client!r}"
        )
    data = load_client_level1_data(client)
    context = _Context(
        bundle=bundle,
        data=data,
        restatements=load_enforced_restatements(client),
        today=today or datetime.now(timezone.utc).date(),
    )
    rows = [
        _company_description(context),
        _guardrail(context),
        _voice_and_rules(context),
        _cta_types(context),
        _icp_and_segment(context),
        _persona(context),
        _positioning(context),
        _proof_point(context),
        _competitors(context),
    ]
    if data is None:
        rows.append(_missing_client_data(context))
    return ReadinessReport(
        client=client,
        digest=bundle.digest,
        page_count=len(bundle.pages),
        link_count=len(bundle.links),
        claim_count=sum(len(page.claims) for page in bundle.pages),
        rows=tuple(rows),
        cross_cutting=_cross_cutting(context),
        client_data_present=data is not None,
    )


# ---------------------------------------------------------------------------
# the nine rows
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Context:
    bundle: BrainBundle
    data: ClientLevel1Data | None
    restatements: tuple[EnforcedRestatement, ...]
    today: date

    @property
    def pages(self) -> tuple[BundlePage, ...]:
        return self.bundle.pages

    @property
    def restatement_rules(self) -> tuple[str, ...]:
        """The engine-enforced rule ids the copy check ran against, sorted."""

        return tuple(sorted({item.rule for item in self.restatements}))

    def of_type(self, page_type: str) -> tuple[BundlePage, ...]:
        return tuple(page for page in self.pages if page.page_type == page_type)

    def gates(self, pages: tuple[BundlePage, ...]) -> tuple[PageGate, ...]:
        return tuple(_gate(page, self.today) for page in pages)


def _gate(page: BundlePage, today: date) -> PageGate:
    verified_on = date.fromisoformat(page.last_verified) if page.last_verified else None
    dated = bool(verified_on and page.review_ttl)
    stale = bool(dated and today > verified_on + timedelta(days=page.review_ttl))
    within_ttl = dated and not stale
    accepted = page.status == "accepted"
    return PageGate(
        slug=page.slug,
        page_type=page.page_type,
        accepted=accepted,
        cited=_cited(page),
        verified=within_ttl,
        # The strict gate: a date on a proposal is a stamp, not a verification.
        fresh=accepted and within_ttl,
        stale=stale,
        stamped_not_verified=within_ttl and not accepted,
    )


def _cited(page: BundlePage) -> bool:
    """The Spec's citation gate: page-level sources, or a claim's own source."""

    return bool(page.source_refs) or any(claim.source_ref for claim in page.claims)


def _flatten(text: str) -> str:
    """One comparison form for a phrase and a page: lower case, runs of space collapsed."""

    return re.sub(r"\s+", " ", text or "").strip().lower()


def _owner_pointers(page: BundlePage) -> tuple[tuple[str, str], ...]:
    """The Spec's read-only pointers on this page, as ``(rule id, owner)``.

    Structural, never prose: ``kind: engine_rule_owner`` + ``link_type: rule_owner`` + an owner
    in ``path`` or ``target``. The rule id is what lets a pointer excuse only the rule it
    names; a ref without one still points at an engine, so it is returned with ``""``.
    """

    pointers: list[tuple[str, str]] = []
    for ref in page.source_refs or ():
        if not isinstance(ref, Mapping):
            continue
        if str(ref.get("link_type") or "").strip() != OWNER_POINTER_LINK_TYPE:
            continue
        if str(ref.get("kind") or "").strip() != OWNER_POINTER_KIND:
            continue
        owner = str(ref.get("path") or ref.get("target") or "").strip()
        if owner:
            pointers.append((str(ref.get("rule") or "").strip(), owner))
    return tuple(pointers)


def _owner_pointer(page: BundlePage) -> str:
    """The engine a guardrail points at, or ``""`` when it keeps its own copy."""

    pointers = _owner_pointers(page)
    return pointers[0][1] if pointers else ""


def _rule_restatements(
    page: BundlePage, restatements: tuple[EnforcedRestatement, ...]
) -> tuple[EnforcedRestatement, ...]:
    """The recorded restatements of an engine-owned rule that this page states as its own.

    A page states a rule as its own when it carries a phrase the client's own copy used and
    does not point at that rule's owner. There is no other escape: a ``[[wikilink]]`` counts
    for nothing, because one pointer page can name every rule (see the module docstring).

    The reading is a superset of the merge gate's -- it looks at the title as well as the body
    and it ignores case and whitespace -- so it never misses a copy the gate would catch. It
    is looser in exactly one documented place: the gate fails a page that carries the phrase
    at all, while the Spec lets a pointer stand in place of the copy.
    """

    if not restatements:
        return ()
    pointed = {rule for rule, _ in _owner_pointers(page)}
    text = _flatten(f"{page.title}\n{page.body}")
    return tuple(
        item for item in restatements if item.rule not in pointed and _flatten(item.phrase) in text
    )


def _excused_restatements(
    page: BundlePage, restatements: tuple[EnforcedRestatement, ...]
) -> tuple[tuple[EnforcedRestatement, str], ...]:
    """Recorded phrases this page carries that its own pointer to that rule's owner excuses.

    Reported rather than swallowed. The merge gate fails a page that carries a recorded phrase
    at all, pointer or not, because a pointer *and* a copy is not "at most a pointer"; this
    report follows the Spec, which allows the pointer in place of the copy -- so a PASS has to
    say what that exemption suppressed, or the scoreboard would be quietly looser than the
    gate in exactly the case the gate rejects.
    """

    owners: dict[str, str] = {}
    for rule, owner in _owner_pointers(page):
        owners.setdefault(rule, owner)
    if not owners:
        return ()
    text = _flatten(f"{page.title}\n{page.body}")
    excused: dict[str, tuple[EnforcedRestatement, str]] = {}
    for item in restatements:
        owner = owners.get(item.rule)
        if owner and _flatten(item.phrase) in text:
            excused.setdefault(item.rule, (item, owner))
    return tuple(excused[rule] for rule in sorted(excused))


def _engine_rule_copies(
    context: _Context,
) -> tuple[tuple[str, EnforcedRestatement], ...]:
    """Every engine-rule copy in the bundle: one entry per page and rule, in page order.

    A page that carries two of one rule's recorded phrases restates that rule once, so the
    first phrase that matched is the one reported; a page that restates several rules reports
    them ordered by rule id, which keeps the list stable for a reader and for a test.
    """

    found: list[tuple[str, EnforcedRestatement]] = []
    for page in context.pages:
        hits = _rule_restatements(page, context.restatements)
        if not hits:
            continue
        by_rule: dict[str, EnforcedRestatement] = {}
        for item in hits:
            by_rule.setdefault(item.rule, item)
        found.extend((page.slug, by_rule[rule]) for rule in sorted(by_rule))
    return tuple(found)


def _describe_copies(copies: tuple[tuple[str, EnforcedRestatement], ...]) -> str:
    """The copies as a reader can act on them: the page, the rule, and the phrase that matched."""

    return "; ".join(f"{slug} ({item.rule}: {item.phrase!r})" for slug, item in copies)


def _copy_scope_text(
    client: str,
    rules: tuple[str, ...],
    *,
    phrases: int | None = None,
) -> str:
    """What the copy check could see, so a count of zero is never read as a clean bill."""

    if not rules:
        return (
            f"copy check not possible: fixtures/{client}/{bundle_curation.CURATION_FIXTURE}.yaml "
            "records no engine-enforced rule, so no restatement could be recognised -- an "
            "unknown is not a clean pass"
        )
    table = f"{len(rules)} engine-enforced rule(s)"
    if phrases is not None:
        table = f"{phrases} recorded restatement phrase(s) across {table}"
    return (
        f"copy check against the {table} in this client's curation, matched on each page's "
        "title and body ignoring case: a paraphrase in words the table does not record is "
        "not caught (the table is where a new wording is added)"
    )


def _company_description(context: _Context) -> ReadinessRow:
    pages = context.of_type("company-description")
    reasons: list[str] = []
    ok = bool(pages)
    if not pages:
        reasons.append("no company-description page: the profile has no brand description")
    brands = context.data.brands if context.data else ()
    if pages and context.data is None:
        reasons.append("client data missing, so 'one page per brand' cannot be checked")
    for brand in brands:
        key = _name_key(brand)
        found = [
            page for page in pages if key in _name_key(page.slug) or key in _name_key(page.title)
        ]
        if not found:
            ok = False
            reasons.append(f"no company-description page names the brand {brand!r}")
    for page in pages:
        engagement = ENGAGEMENT_MARKERS.findall(page.body)
        if engagement:
            ok = False
            reasons.append(
                f"{page.slug}: body carries vendor-engagement wording "
                f"({sorted({match.strip().lower() for match in engagement})}), which describes "
                "the engagement rather than the client's own business (heuristic)"
            )
        has_sender = bool(
            (page.facets or {}).get("sender_identity") or SENDER_IDENTITY.search(page.body)
        )
        if not has_sender:
            ok = False
            reasons.append(
                f"{page.slug}: no sender identity (a 'Sender identity:' line or the "
                "'sender_identity' facet): the agent has no name to sign as"
            )
        if not _cited(page):
            reasons.append(f"{page.slug}: no citation (informational; the Spec wants one)")
    if ok and pages:
        reasons.append(
            f"one description per brand ({len(brands)} brand(s)), about the client, with a "
            "sender identity"
        )
    return _row(
        "company-description",
        "company-description per brand + sender identity",
        ORG,
        ok,
        reasons,
        context.gates(pages),
    )


def _guardrail(context: _Context) -> ReadinessRow:
    pages = context.of_type("guardrail")
    reasons: list[str] = []
    ok = bool(pages)
    if not pages:
        reasons.append("no guardrail page: the agent has no stated limit on what it may claim")

    claim_limits = [page.slug for page in pages if CLAIM_LIMIT_MARKERS.search(page.body)]
    if pages and not claim_limits:
        ok = False
        reasons.append(
            "no guardrail states a claim limit (what the agent must never claim) (heuristic)"
        )
    compliance = [page.slug for page in pages if COMPLIANCE_MARKERS.search(page.body)]
    if pages and not compliance:
        ok = False
        reasons.append(
            "no guardrail carries compliance wording (unsubscribe, consent, a legal or "
            "regulatory limit) (heuristic)"
        )
    guardrail_slugs = {page.slug for page in pages}
    copies = tuple(
        (slug, item)
        for slug, item in _engine_rule_copies(context)
        if slug in guardrail_slugs
    )
    if copies:
        ok = False
        reasons.append(
            "engine-enforced rule held as a Brain copy, with no read-only "
            f"`link_type: {OWNER_POINTER_LINK_TYPE}` pointer naming that rule: "
            f"{_describe_copies(copies)}"
        )
    reasons.append(
        _copy_scope_text(
            context.bundle.client,
            context.restatement_rules,
            phrases=len(context.restatements),
        )
    )
    excused = [
        (page.slug, item, owner)
        for page in pages
        for item, owner in _excused_restatements(page, context.restatements)
    ]
    if excused:
        reasons.append(
            "recorded restatement excused by the read-only pointer to that rule's owner "
            "(the merge gate fails a page that carries the phrase at all; the Spec allows "
            "the pointer in place of the copy): "
            + "; ".join(
                f"{slug} ({item.rule}: {item.phrase!r} -> {owner})"
                for slug, item, owner in excused
            )
        )
    pointers = [page.slug for page in pages if _owner_pointer(page)]
    if pointers:
        reasons.append(f"read-only pointers to a rule owner: {pointers}")
    if claim_limits:
        reasons.append(f"claim limits in {claim_limits}")
    if compliance:
        reasons.append(f"compliance wording in {compliance}")
    return _row(
        "guardrail",
        "guardrail: claim limits + compliance wording",
        ORG,
        ok,
        reasons,
        context.gates(pages),
    )


def _voice_and_rules(context: _Context) -> ReadinessRow:
    pages = context.of_type("voice-and-rules")
    reasons = (
        [f"voice-and-rules present: {[page.slug for page in pages]}"]
        if pages
        else ["no voice-and-rules page: tone and sender identity are unstated"]
    )
    uncited = [page.slug for page in pages if not _cited(page)]
    if uncited:
        reasons.append(f"no citation (informational): {uncited}")
    return _row(
        "voice-and-rules",
        "voice-and-rules",
        ORG,
        bool(pages),
        reasons,
        context.gates(pages),
    )


def _first_bounded_ask(page: BundlePage) -> str:
    """The first enumerated ask that carries a bound, or ``""`` when the body lists none."""

    for match in CTA_LIST_ITEM.finditer(page.body or ""):
        item = match.group(1).strip()
        if CTA_ASK.search(item) and CTA_BOUND.search(item):
            return _shorten(item, 160)
    return ""


def _shorten(text: str, limit: int) -> str:
    """``text`` cut at a word boundary inside ``limit``, so a quoted item is not cut mid-word."""

    if len(text) <= limit:
        return text
    return f"{text[:limit].rsplit(' ', 1)[0]}..."


def _cta_types(context: _Context) -> ReadinessRow:
    """The allowed CTA types: a governed list a page states, labelled or enumerated."""

    labelled = [
        page.slug
        for page in context.pages
        if (page.facets or {}).get("cta_types") or CTA_LABEL.search(page.body)
    ]
    governed = [
        (page.slug, _first_bounded_ask(page))
        for page in context.pages
        if page.page_type in CTA_PAGE_TYPES and CTA_TITLE.search(page.title)
    ]
    governed = [(slug, item) for slug, item in governed if item]
    named = [page.slug for page in context.pages if "cta" in _name_key(page.title)]
    found = set(labelled) | {slug for slug, _ in governed} | set(named)
    pages = tuple(page for page in context.pages if page.slug in found)

    ok = bool(labelled) or bool(governed)
    reasons: list[str] = []
    if labelled:
        reasons.append(f"allowed CTA types stated in {labelled}")
    for slug, item in governed:
        reasons.append(
            f"{slug}: the allowed ask is stated as a governed list (heuristic: a "
            f"{' or '.join(CTA_PAGE_TYPES)} page whose title names the allowed CTA types and "
            f"whose body lists at least one bounded ask, here {item!r})"
        )
    if not ok:
        if named:
            reasons.append(f"a page names CTA in its title ({named}) but states no allowed list")
        reasons.append(
            "no page states the allowed CTA types (an 'Allowed CTA types:' list, the "
            "'cta_types' facet, or a governed list of bounded asks under a title that names "
            "them): Sequence Builder picks the CTA and has no limit to pick within"
        )
    return _row(
        "cta-types",
        "allowed CTA types",
        ORG,
        ok,
        reasons,
        context.gates(pages),
    )


def _icp_and_segment(context: _Context) -> ReadinessRow:
    icp = context.of_type("icp")
    segments = context.of_type("segment")
    pages = icp + segments
    reasons: list[str] = []
    ok = bool(icp) and bool(segments)
    if not icp:
        reasons.append("no icp page: nothing states who fits")
    if not segments:
        reasons.append("no segment page: nothing states which segments the profile targets")
    for page in icp:
        if not FIT_MARKERS.search(page.body):
            ok = False
            reasons.append(f"{page.slug}: no labelled fit rules ('Must:' / 'Qualifies when:')")
        if not DISQUALIFIER_MARKERS.search(page.body):
            ok = False
            reasons.append(f"{page.slug}: no disqualifiers ('Exclude:' / 'Disqualifies:')")
        internal = sorted({match.lower() for match in INTERNAL_SCORING_MARKERS.findall(page.body)})
        if internal:
            ok = False
            reasons.append(
                f"{page.slug}: the customer-facing ICP body carries internal scoring language "
                f"({internal}) that an agent could quote to a prospect (heuristic)"
            )
    uncited_segments = [page.slug for page in segments if not _cited(page)]
    if segments and len(uncited_segments) == len(segments):
        reasons.append(f"no segment page is cited (informational): {uncited_segments}")
    if ok:
        reasons.append(
            f"icp with fit rules and disqualifiers, plus {len(segments)} segment page(s)"
        )
    return _row(
        "icp-and-segment",
        "icp + segment: fit rules and disqualifiers",
        PROFILE,
        ok,
        reasons,
        context.gates(pages),
    )


def _persona(context: _Context) -> ReadinessRow:
    pages = context.of_type("persona")
    reasons: list[str] = []
    ok = bool(pages)
    if not pages:
        reasons.append("no persona page: nothing tells the agent who it is writing to")
    roles = context.data.icp_roles if context.data else ()
    if roles:
        covered = [
            role
            for role in roles
            if any(_name_key(role) in _name_key(page.title) for page in pages)
        ]
        missing = [role for role in roles if role not in covered]
        reasons.append(
            f"{len(covered)} of {len(roles)} ICP-named roles have their own persona page "
            f"(heuristic: the role's name in the persona page's title; covered: {covered}; "
            f"missing: {missing})"
        )
    elif pages:
        reasons.append(
            "the ICP's named roles are not recorded for this client, so role coverage is " "unknown"
        )
    if pages:
        reasons.append(f"persona pages: {[page.slug for page in pages]}")
    return _row(
        "persona",
        "at least one persona",
        PROFILE,
        ok,
        reasons,
        context.gates(pages),
    )


def _positioning(context: _Context) -> ReadinessRow:
    pages = context.of_type("positioning")
    reasons: list[str] = []
    ok = bool(pages)
    if not pages:
        reasons.append("no positioning page: nothing states what makes the client different")
    carriers = [page.slug for page in pages if DIFFERENTIATOR_MARKERS.search(page.body)]
    if pages and not carriers:
        ok = False
        reasons.append(
            "no positioning page makes a differentiator statement (heuristic: a differentiator "
            "marker such as 'differentiat', 'unlike', 'replaces fragmented')"
        )
    if carriers:
        reasons.append(
            "a differentiator statement is present, which is the Level 1 minimum; the two "
            "coverage counts below are what W2/W3 add"
        )
    if pages:
        segments = context.of_type("segment")
        rivals = context.data.direct_competitors if context.data else ()
        for page in pages:
            sentences = _SENTENCE.split(page.body)
            covered_segments = [
                segment.slug
                for segment in segments
                if any(
                    _name_key(segment.title) in _name_key(sentence)
                    and DIFFERENTIATOR_MARKERS.search(sentence)
                    for sentence in sentences
                )
            ]
            covered_rivals = [
                rival
                for rival in rivals
                if any(
                    _name_key(rival) in _name_key(sentence)
                    and DIFFERENTIATOR_MARKERS.search(sentence)
                    for sentence in sentences
                )
            ]
            uncovered_segments = [
                segment.slug for segment in segments if segment.slug not in covered_segments
            ]
            uncovered_rivals = [rival for rival in rivals if rival not in covered_rivals]
            reasons.append(
                f"{page.slug}: value props per segment {len(covered_segments)} of "
                f"{len(segments)} (no value prop for {uncovered_segments}); per-rival "
                f"differentiators {len(covered_rivals)} of {len(rivals)} (no differentiator "
                f"for {uncovered_rivals}) (heuristic: a sentence naming the segment or rival "
                "and a differentiator marker)"
            )
    return _row(
        "positioning",
        "positioning with differentiators",
        PROFILE,
        ok,
        reasons,
        context.gates(pages),
    )


def _proof_point(context: _Context) -> ReadinessRow:
    pages = context.of_type("customer-proof")
    reasons: list[str] = []
    no_proof_note = [
        page.slug
        for page in context.pages
        if NO_PROOF_STATEMENT.search(page.body) and DISCOVERY_CTA.search(page.body)
    ]
    entity_pages = [page.slug for page in pages if ENTITY_RECORD_MARKERS.search(page.body)]
    real_proof = [page.slug for page in pages if page.slug not in entity_pages]
    ok = bool(real_proof) or bool(no_proof_note)
    if not pages and not no_proof_note:
        reasons.append(
            "no customer-proof page and no 'no proof, use a discovery CTA' note (heuristic)"
        )
    if pages and not real_proof and not no_proof_note:
        reasons.append(
            "every customer-proof page reads as an account or hierarchy record, not as a "
            f"customer result (heuristic): {entity_pages}"
        )
    if real_proof:
        reasons.append(f"customer-proof pages that are not account records: {real_proof}")
    if no_proof_note:
        reasons.append(
            f"a page states there is no proof and to use a discovery CTA: {no_proof_note}"
        )
    return _row(
        "proof-point",
        "approved proof point (or a 'no proof' note)",
        PROFILE,
        ok,
        reasons,
        context.gates(pages),
    )


def _competitors(context: _Context) -> ReadinessRow:
    pages = context.of_type("competitor")
    reasons: list[str] = []
    if context.data is None:
        return _row(
            "competitors",
            COMPETITORS_LABEL,
            PROFILE,
            False,
            [
                "client data missing: the direct rivals are not recorded for this client, so "
                "coverage cannot be scored (a client with no data file never passes silently)"
            ],
            context.gates(pages),
        )
    rivals = context.data.direct_competitors
    by_key: dict[str, BundlePage] = {}
    for page in pages:
        by_key.setdefault(_name_key(page.slug), page)
        by_key.setdefault(_name_key(page.title), page)
    missing = [rival for rival in rivals if _name_key(rival) not in by_key]
    guidance: list[str] = []
    stubs: list[str] = []
    for rival in rivals:
        page = by_key.get(_name_key(rival))
        if page is None:
            continue
        if TALK_GUIDANCE_MARKERS.search(page.body):
            guidance.append(rival)
        if STUB_COMPETITOR.search(page.body):
            stubs.append(page.slug)
    ok = bool(pages) and not missing and len(guidance) == len(rivals)
    if not pages:
        reasons.append("no competitor page at all")
    if missing:
        reasons.append(f"no competitor page for direct rival(s) {missing}")
    if rivals and len(guidance) < len(rivals):
        reasons.append(
            f"{len(guidance)} of {len(rivals)} direct rivals have a page that says how the "
            "client may talk about it (heuristic vocabulary: 'how to talk', 'never say', "
            "'position against', 'talk track', ...)"
        )
    if stubs:
        reasons.append(
            f"pages that still open with the catalog stub "
            f"('Property management software vendor.'): {stubs}"
        )
    unlisted = [
        page.slug
        for page in pages
        if _name_key(page.slug) not in {_name_key(rival) for rival in rivals}
        and _name_key(page.title) not in {_name_key(rival) for rival in rivals}
    ]
    if unlisted:
        reasons.append(
            f"competitor pages outside the direct-rival set (report only, the client does not "
            f"target those segments today): {unlisted}"
        )
    if ok:
        reasons.append(f"a page per direct rival, each saying how to talk about it: {guidance}")
    return _row(
        "competitors",
        COMPETITORS_LABEL,
        PROFILE,
        ok,
        reasons,
        context.gates(pages),
    )


def _missing_client_data(context: _Context) -> ReadinessRow:
    return _row(
        "client-data",
        f"Level 1 client data for {context.bundle.client}",
        ORG,
        False,
        [
            f"no {CLIENT_DATA_FIXTURE}.yaml in this client's fixture directory: the direct "
            "rivals, the segments it does not target and the roles its ICP names are unknown, "
            "so the competitor and persona rows cannot pass"
        ],
        (),
    )


def _row(
    item: str,
    label: str,
    scope: str,
    ok: bool,
    reasons: list[str],
    pages: tuple[PageGate, ...],
) -> ReadinessRow:
    return ReadinessRow(
        item=item,
        label=label,
        scope=scope,
        verdict=PASS if ok else FAIL,
        reasons=tuple(reasons) or ("no check ran",),
        pages=pages,
    )


# ---------------------------------------------------------------------------
# cross-cutting counts
# ---------------------------------------------------------------------------


def _cross_cutting(context: _Context) -> CrossCutting:
    copies = _engine_rule_copies(context)
    return CrossCutting(
        page_count=len(context.pages),
        pages_without_citation=tuple(page.slug for page in context.pages if not _cited(page)),
        pages_without_freshness=tuple(
            page.slug for page in context.pages if not (page.last_verified and page.review_ttl)
        ),
        pages_stale=tuple(page.slug for page in context.pages if _gate(page, context.today).stale),
        pages_stamped_not_verified=tuple(
            page.slug for page in context.pages if _gate(page, context.today).stamped_not_verified
        ),
        engine_rule_copies=tuple(dict.fromkeys(slug for slug, _ in copies)),
        engine_rule_copy_findings=tuple(
            (slug, f"{item.rule}: {item.phrase}") for slug, item in copies
        ),
        engine_rule_restatement_rules=context.restatement_rules,
        call_source_tech_stack=tuple(
            page.slug
            for page in context.pages
            if page.page_type == "tech-stack" and _is_call_source(page)
        ),
        entity_evidence_pages=tuple(
            page.slug
            for page in context.pages
            if page.page_type == "customer-proof" and ENTITY_RECORD_MARKERS.search(page.body)
        ),
        tier0=_tier0_budget(context),
    )


def _tier0_budget(context: _Context) -> Tier0Budget:
    """The always-loaded core: how many pages, how big, and whether the summary page exists."""

    typed = tuple(page for page in context.pages if page.page_type in TIER0_PAGE_TYPES)
    goal_metric = tuple(page for page in typed if page.page_type == "goal-metric")
    summaries = tuple(page for page in goal_metric if _is_tier0_goal_metric(page))
    # ADR-49 Q3: one summary page in the core, the dated readings load on demand. Until a
    # summary exists every dated page is still loaded on every run, which is the cost Q3
    # addresses -- so without one the whole goal-metric set counts.
    core = (
        tuple(page for page in typed if page.page_type != "goal-metric") + summaries
        if summaries
        else typed
    )
    characters = sum(len(page.title) + len(page.body) for page in core)
    estimate = -(-characters // TIER0_CHARS_PER_TOKEN)
    return Tier0Budget(
        page_types=TIER0_PAGE_TYPES,
        pages=len(core),
        characters=characters,
        estimated_tokens=estimate,
        token_cap=TIER0_TOKEN_CAP,
        goal_metric_pages=len(goal_metric),
        goal_metric_summary_pages=tuple(page.slug for page in summaries),
    )


def _is_tier0_goal_metric(page: BundlePage) -> bool:
    """Whether this goal-metric page is the Tier 0 summary. **Heuristic** (ADR-49 Q3).

    Three signals, in order of strength: a ``tier: 0`` (or ``tier_0``/``tier0``) facet, the
    ``<type>-summary`` slug convention, and a labelled Tier 0 heading in the body.
    """

    facets = page.facets or {}
    tier = facets.get("tier")
    # ``0`` is the value the marker carries, and it is falsy, so test the string form only.
    if tier is not None and str(tier).strip() == "0":
        return True
    if facets.get("tier0") or facets.get("tier_0"):
        return True
    if page.slug in {f"{page.page_type}-summary", f"{page.page_type}-core-summary"}:
        return True
    return bool(TIER0_FLAG.search(page.body))


def _is_call_source(page: BundlePage) -> bool:
    """A call transcript filed as the client's tech stack. **Heuristic**."""

    if page.title.strip().lower().startswith("source:"):
        return True
    turns = re.findall(r"(?:^|\s)[A-Z][\w.'-]*(?: [A-Z][\w.'-]*)?:\s", page.body)
    return len(turns) >= 2


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------


def readiness_payload(report: ReadinessReport) -> dict[str, Any]:
    """The report as plain JSON-ready data, so ``--json`` and a test read the same shape."""

    def gates(pages: tuple[PageGate, ...]) -> list[dict[str, Any]]:
        return [
            {
                "slug": gate.slug,
                "page_type": gate.page_type,
                "accepted": gate.accepted,
                "cited": gate.cited,
                "verified": gate.verified,
                "fresh": gate.fresh,
                "stale": gate.stale,
                "stamped_not_verified": gate.stamped_not_verified,
            }
            for gate in pages
        ]

    cross = report.cross_cutting
    return {
        "client": report.client,
        "digest": report.digest,
        "page_count": report.page_count,
        "link_count": report.link_count,
        "claim_count": report.claim_count,
        "client_data_present": report.client_data_present,
        "rows": [
            {
                "item": row.item,
                "label": row.label,
                "scope": row.scope,
                "verdict": row.verdict,
                "reasons": list(row.reasons),
                "pages": gates(row.pages),
            }
            for row in report.rows
        ],
        "cross_cutting": {
            "page_count": cross.page_count,
            "pages_without_citation": list(cross.pages_without_citation),
            "pages_without_freshness": list(cross.pages_without_freshness),
            "pages_stale": list(cross.pages_stale),
            "pages_stamped_not_verified": list(cross.pages_stamped_not_verified),
            "engine_rule_copies": list(cross.engine_rule_copies),
            "engine_rule_copy_findings": [
                list(finding) for finding in cross.engine_rule_copy_findings
            ],
            "engine_rule_restatement_rules": list(cross.engine_rule_restatement_rules),
            "call_source_tech_stack": list(cross.call_source_tech_stack),
            "entity_evidence_pages": list(cross.entity_evidence_pages),
            "tier0": {
                "page_types": list(cross.tier0.page_types),
                "pages": cross.tier0.pages,
                "characters": cross.tier0.characters,
                "estimated_tokens": cross.tier0.estimated_tokens,
                "token_cap": cross.tier0.token_cap,
                "within_cap": cross.tier0.within_cap,
                "goal_metric_pages": cross.tier0.goal_metric_pages,
                "goal_metric_summary_pages": list(cross.tier0.goal_metric_summary_pages),
            },
        },
    }


def _short_list(values: tuple[str, ...], *, limit: int = 6) -> str:
    if not values:
        return "none"
    shown = ", ".join(values[:limit])
    return shown if len(values) <= limit else f"{shown}, +{len(values) - limit} more"


def render_table(report: ReadinessReport) -> str:
    """The human table: one row per item, its reasons under it, then the cross-cutting counts."""

    passed = sum(1 for row in report.rows if row.passed)
    lines = [
        f"Level 1 readiness - client {report.client} - {report.page_count} pages, "
        f"{report.link_count} links, {report.claim_count} claims - {report.digest}",
        f"{passed} of {len(report.rows)} rows PASS",
        "",
        f"{'item':<48} {'scope':<8} {'verdict':<8} {'pages':>5} {'acc':>5} {'cited':>6} {'fresh':>6}",
    ]
    for row in report.rows:
        lines.append(
            f"{row.label[:48]:<48} {row.scope:<8} {row.verdict:<8} {len(row.pages):>5} "
            f"{sum(gate.accepted for gate in row.pages):>5} "
            f"{sum(gate.cited for gate in row.pages):>6} "
            f"{sum(gate.fresh for gate in row.pages):>6}"
        )
        for reason in row.reasons:
            lines.append(f"    - {reason}")
    cross = report.cross_cutting
    lines.extend(
        [
            "",
            "cross-cutting (informational, not a verdict):",
            f"    pages with no citation: {len(cross.pages_without_citation)}",
            f"      {_short_list(cross.pages_without_citation)}",
            f"    pages with no last_verified+review_ttl: " f"{len(cross.pages_without_freshness)}",
            f"      {_short_list(cross.pages_without_freshness)}",
            f"    pages stale by their own ttl: {len(cross.pages_stale)}",
            f"      {_short_list(cross.pages_stale)}",
            f"    pages stamped with last_verified but not accepted (stamped, not verified: "
            f"not fresh until a person accepts them): {len(cross.pages_stamped_not_verified)}",
            f"      {_short_list(cross.pages_stamped_not_verified)}",
            f"    engine-rule copies in any page type, no rule_owner pointer naming that "
            f"rule (a phrase the client's own copy used): {len(cross.engine_rule_copies)}",
            f"      {_short_list(cross.engine_rule_copies)}",
            *(
                f"        {slug}: {finding}"
                for slug, finding in cross.engine_rule_copy_findings[:6]
            ),
            f"    {_copy_scope_text(report.client, cross.engine_rule_restatement_rules)}",
            f"    call sources typed tech-stack (heuristic): "
            f"{len(cross.call_source_tech_stack)}",
            f"      {_short_list(cross.call_source_tech_stack)}",
            f"    account or hierarchy records typed customer-proof (heuristic): "
            f"{len(cross.entity_evidence_pages)}",
            f"      {_short_list(cross.entity_evidence_pages)}",
            f"    tier 0 core ({', '.join(cross.tier0.page_types)}): "
            f"{cross.tier0.pages} pages, {cross.tier0.characters} characters, "
            f"~{cross.tier0.estimated_tokens} tokens against the {cross.tier0.token_cap}-token "
            f"cap (ADR-49 Q4) -> "
            f"{'within cap' if cross.tier0.within_cap else 'OVER CAP'}",
            f"    goal-metric summary page in the core (ADR-49 Q3, heuristic): "
            f"{_short_list(cross.tier0.goal_metric_summary_pages)} "
            f"of {cross.tier0.goal_metric_pages} goal-metric page(s)",
        ]
    )
    return "\n".join(lines)


def _name_key(value: str) -> str:
    """A page title, slug or rival name reduced to one comparison key."""

    return _NAME_KEY.sub("-", str(value or "").lower()).strip("-")
