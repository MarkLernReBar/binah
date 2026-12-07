"""The recorded curation of a frozen Brain bundle: what a re-export cannot reproduce.

``export_brain_bundle`` writes a bundle straight from one organization's Brain, and
:func:`organization_knowledge.brain_bundle.digest_payload` hashes only data, so a
regeneration is normally a plain ``git diff``. The shipped client file is that export
**plus** a curation, because the migration produced eight defects that a re-export would
faithfully reproduce:

* 19 ``talk-track`` pages were exact duplicates of a sibling — byte-identical body, equal
  claims, every other field equal, slugs differing only in punctuation
  (``talk-track-1a--rich-…`` beside ``talk-track-1a-rich-…``). The loader saw two pages, so
  a reviewer saw each of those talk tracks twice in the review queue. The duplicate is
  dropped and the hyphen-clean slug is kept **verbatim**, including its own ``as_of``.
* 5 ``customer-proof`` pages were blank contact scrapes (``content_length: 0``, no emails,
  no preview). They read as proof with no content.
* the ``positioning`` body was truncated by the master-prompt reader's section lookahead at
  the next capitalised line, losing three of four competitors and the differentiation
  sentence. The body is replaced from the corrected extraction of the tracked source, never
  hand-written, and a test pins the committed body to that extraction.
* the ``pricing`` body cited a document that contains no pricing. It is replaced with the
  honest statement the tracked fixture carries.

Two further defects are misfilings and malformations rather than removals, and they are the
kind a re-export reproduces exactly (A1d):

* seven pages carry the wrong ``page_type``, recorded per client in
  ``fixtures/<client>/bundle_curation.yaml`` because a slug is one client's page and client
  vocabulary is data, not product code. Six state a standing business rule — how the team
  works — and are typed either as something a person says (``talk-track``) or as an open
  question (``open-question``); they are ``guardrail``. The type says what kind of
  statement a page is, and ``status: proposed`` already says nobody has approved it yet, so
  two of the six stay proposed rules rather than decided ones and the retype does not touch
  their status. One further page is a size cohort typed ``competitor``; it is a ``segment``.
  A page's *behaviour* is derived from its type, so a retype moves ``page_group`` with it,
  through the product's own :data:`~organization_knowledge.models.PAGE_GROUPS`: a page cannot
  load with a behaviour its type does not have.
* three bodies are Python list reprs (the text starts ``['…``) because the migration reader
  serialised a section instead of writing it out. Each becomes one ``- item`` per element,
  with nothing dropped.

Three further defects are content, not shape (W1), and all three are recorded data: the Brain
holding copies of rules that an engine enforces, raw call transcripts filed as the company's
own tools, and franchise-hierarchy cases filed as customer proof.

* **A rule an engine enforces is not the Brain's knowledge.** Rev 37 of the baseline spec,
  "Rules stay with their owner": the Brain holds at most a read-only pointer, with the rule
  owner as the source authority and a freshness window, and it never keeps its own copy. Six
  ``guardrail`` pages restated a rule the v3 engine already enforces, and six more were rule
  copies misfiled as ``goal-metric`` facts. They are dropped with their reasons, and ONE
  added page lists each enforced rule by name with the code that owns it; the fixture's
  ``enforced_rules`` section is the same rule list as data, so the pointer, the real files and
  the tests read one table. Two of the dropped rules are not enforced anywhere — their own
  bodies say "Needs approval. Does not exist today" — so they are engine-backlog proposals
  rather than knowledge, and their reasons say so. One is a duplicate of a kept ``decision``.
* **A call transcript is a raw source, not the company's tool stack.** Six ``tech-stack``
  pages carried raw discovery-call transcripts, up to 50,000 characters each. Raw sources are
  never the Brain's own pages. A kept page's ``source_refs`` entry that pointed at one of them
  keeps its ``path`` — the transcript file the source really is — and loses only the
  ``target`` page pointer, because the pointer this module made dead is not a fact a person
  decided.
* **A hierarchy case that nobody has decided is a gap, not proof.** Two ``customer-proof``
  pages recorded a franchise network whose parent-policy question is unresolved. That is an
  ``open-question`` by the spec's own definition, and a retype changes the filing without
  touching the body or the claims.

Three additions record what a person decided about a page's **text**, which the export cannot
reproduce either:

* a page the curation **adds**, because the knowledge is a pointer rather than a copy;
* a page whose body is **replaced** from a tracked source (the ``company-description`` that
  described the engagement rather than the company, and the ``icp`` body that quoted internal
  admission thresholds a customer could be shown);
* a claim that **moves** to the page it belongs to, when the page a migration filed it on is
  the wrong one (the company's four engagement claims are not the company's description).

Two more are the pages that are not knowledge at all (A1f), and they are removals rather than
repairs:

* 58 pages carry a ``page_type`` outside the 27 catalog keys — ``outcome`` 38, ``source`` 10,
  ``index`` 6, ``agent`` 4. The product can show such a page (the review queue files it as
  "other", the library calls it a native page), but a bundle is a client's business
  knowledge and these rows are the migration's own artefacts: an outcome log entry, a
  provenance label, a navigation page, an agent's runbook. Every one is dropped, and with
  them the declaration the loader would have needed: this file carries no legacy type. The
  *types* are recorded per client rather than named here, because which of the ten
  non-catalog types is junk is a statement about one client's migration — a page outside the
  catalog that the file does not name is refused, never dropped on a guess.
* 7 ``preference-*`` pages and one nightly-job artifact
  (``dreaming-unlinked-accepted-pages-…``, typed ``glossary``, carrying three glossary
  claims) are text the migration filed as knowledge. The preference pages are fragments of
  call transcripts — "always use Johnny or whatever the case is" — and the artifact is a
  scan the dreaming job wrote about its own output. A slug is one client's page, so these
  are recorded per client in ``fixtures/<client>/bundle_curation.yaml`` as
  ``drop: {<slug>: <reason>}`` and ``drop_types: {<page_type>: <reason>}``, each with the
  reason it is not knowledge.

Dropping a page must not leave a pointer at it. A link with a dropped endpoint is dropped
and counted; a claim belongs to its page and goes with it. A kept page's body may still name
a dropped page in a ``[[Title]]`` wikilink — mostly the ``Evidence: [[Source: …]]`` footer
— and those are rewritten to their own plain text, brackets removed and words kept, because
the words are evidence a reader can still use while the page they pointed at is gone. A
body rewritten this way is recorded as ``proposed``, and ``provenance.bodies_rewritten``
names every page it happened to.

The added page, the replaced bodies and the moved claims are recorded the same way, in the
same per-client file, and for the same reason: each is a person's decision about one client's
pages, and a re-export cannot reproduce it. A rule that adds a page always adds it as
``proposed`` and refuses an entry that says otherwise, because no model approves its own work
and a fixture is not a person; its other fields are fixed defaults and not data — no
``last_verified``, because a date would make the rule unwritable on the next pass (*today*
moves and the digest moves with it), no claims, the root folder, ``visibility: org`` and the
system author — since a fixture records what a person decided, and those are not decisions.
A rule that replaces a body records the page as ``proposed``, because the acceptance described
the old text; the rule's ``sources`` replace the page's
``source_refs`` only when the rule names them, so a body repair does not silently drop a
provenance entry. A moved claim travels with its own ``source_ref`` and status, and the page
it lands on is recorded as ``proposed``, because that page now carries a claim nobody read
there. The pointer page's ``source_refs`` carry the structural marker a readiness check reads
with no prose parsing — ``kind: engine_rule_owner``, ``link_type: rule_owner``, the rule name
and the repo-relative owner path — and the fixture's ``enforced_rules`` is the same list as
data, so the page, the marker and the enforcing file cannot drift apart without a test
reddening.

A page whose body this module rewrites is recorded as ``proposed``: the snapshot's
``accepted`` described the old text, and acceptance is a person's act. A rewrite the file
already records as ``accepted`` is therefore refused rather than applied quietly — for the
serialised-body rule. The wikilink rewrite is the one exception, and deliberately: it keeps
every word the person read and only removes a pointer this module itself made dead, so it
proposes the page instead of refusing it. The curation is deterministic, so
``curate_document`` applied to the uncurated export reproduces this file's data (the
``curated_at`` timestamp and the ``curation`` sentence are outside the digest), and applied
to the shipped file it changes no page, link or digest: the shipped data is its fixed point.
``provenance.curation`` carries the earlier passes forward rather than restating them as
zeroes, and ``provenance.dropped_pages`` / ``provenance.bodies_rewritten`` carry their
records forward the same way, so a second pass that changes nothing reproduces the sentence
byte for byte and cannot forget why a page is absent. The test suite asserts that fixed
point and every rule case by case; the reproduction itself ran once, when this file was
written.

``lint_document`` is the guard, not a second validator: ``brain_bundle._parse_links``
already refuses a dangling link and ``_parse_pages`` a repeated slug, so the lint names the
defects those checks tolerate — which is exactly the class this file shipped. The one rule it
states twice is deliberate: ``brain_bundle`` refuses a catalog type whose ``page_group``
disagrees at load time, and the lint says the same thing as a readable finding before a
145-page load spends the refusal, so a retype that forgets the behaviour is named, not
diagnosed from a fixture dump.

Like the drop rules, the added-page and body-replacement findings are about **inconsistency**,
not completeness: a document this function sees may be a subset (a test fixture, a raw export
before the curation ran, a projection), so "the client records an added page" cannot mean
"this document must carry it". A page that is present and is not the page the rule records is
a rule that did not run, and that is a finding. A ``source_refs`` entry marked ``rule_owner``
whose path this repository does not carry is a finding too, because the pointer's whole claim
is that the owner is readable.
"""

from __future__ import annotations

import ast
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence, Set

from .. import brain_bundle
from ..business_pages import PAGE_CATALOG
from ..models import CONFIDENCE_LEVELS, PAGE_GROUPS
from ..wiki_articles import canonical_slug
from . import battle_card_reader
from .client_data import ClientFixtureError, load_client_fixture
from .import_source import SOURCE_ROOTS, ImportSourceError, resolve_source
from .source_provenance import SourceProvenance, SourceProvenanceError

#: Schemes whose value is a page slug rather than a source label. A claim's ``source_ref``
#: is otherwise free text ("Drive · …", "Slack · …"), so only these resolve against the file.
_PAGE_POINTER_SCHEMES = ("brain_page_unlinked",)

#: The provenance key this module writes, so a reader can tell a curated file from a raw
#: export without diffing the data.
CURATED_BY = "organization_knowledge.migration.bundle_curation"

DEDUPLICATION_RULE = (
    "two pages whose bodies are byte-identical are one page: the hyphen-clean slug is kept "
    "verbatim (its own as_of included) and the duplicate is dropped with the links that "
    "duplicate a link the kept page already carries"
)
BLANK_CUSTOMER_PROOF_RULE = (
    "a customer-proof page whose body is a contact scrape with no emails, no preview and "
    "content_length 0 is not proof and is dropped"
)
RETYPE_RULE = (
    "a page that states a standing rule is a guardrail rather than something a person says "
    "or an open question, whether or not the rule has been approved, and a size cohort is a "
    "segment rather than a competitor: the recorded retype rules replace the type and take "
    "the page's behaviour from the product's own PAGE_GROUPS, so a page cannot carry a type "
    "its behaviour contradicts"
)
LIST_BODY_RULE = (
    "a body the migration reader serialised as a Python container is not a section: a list "
    "becomes one '- item' per element with nothing dropped, and a mapping, set or tuple is "
    "refused because only a person can say what it meant"
)
DROP_TYPE_RULE = (
    "a page whose type this client's curation file records as one the migration produced as "
    "junk is dropped with its claims and every link that touched it, and the bundle declares "
    "no legacy type; a page outside the 27 catalog types whose type the file does not name is "
    "refused, because whether it belongs in the bundle is a person's decision and not this "
    "module's"
)
DROP_RECORDED_RULE = (
    "a page this client's curation file names by slug as junk is dropped with its claims and "
    "every link that touched it, and the file records the reason for each slug; a rule whose "
    "page the document does not carry matches nothing and is not refused, because a page an "
    "earlier pass dropped is the steady state and the file's own record is what catches a "
    "typo"
)
WIKILINK_REWRITE_RULE = (
    "a wikilink whose title names a page the curation dropped becomes its own plain text, "
    "brackets removed and words kept, and a body rewritten that way is recorded as proposed"
)
ADDED_PAGE_RULE = (
    "a page this client's curation file adds is added as proposed, with the behaviour the "
    "product derives for its type, the freshness window it records and the source references "
    "the entry names, and every other field is a fixed default rather than data; an entry that "
    "says anything about its own status, or that names a page this bundle already carries with "
    "other data, is refused"
)
BODY_REPLACEMENT_RULE = (
    "a body this client's curation file replaces is written from the tracked extraction the "
    "entry carries, the page is recorded as proposed because the acceptance described the old "
    "text, the entry's sources replace the page's source references only when it names them, "
    "and the confidence it names is the page's, because a fact nobody has confirmed is "
    "unverified rather than stated: a file may record unverified or agent-inferred and never "
    "human-stated, since a person's confirmation is a person's act"
)
MOVED_CLAIM_RULE = (
    "a claim this client's curation file moves travels with its own source reference and "
    "status to the page it belongs to, and the page it lands on is recorded as proposed "
    "because it now carries a claim nobody read there"
)
#: The relation name a recorded conflict link carries. The export writes each relation into
#: the row's ``anchor`` and leaves ``predicate`` null (all 131 of this file's rows do), and
#: ``conflicts_with`` is not one of the closed core predicates, so the anchor is where the
#: relation can honestly live: a reader sees the relation and a query can find it.
CONFLICT_ANCHOR = "conflicts_with"
CONFLICT_LINK_RULE = (
    "a page this client's curation file adds may record the pages it disagrees with: each one "
    "becomes a link row named conflicts_with from the conflict page, because two pages that "
    "contradict each other with no relation between them is a reader's problem to notice and "
    "not the Brain's to state"
)
SOURCE_REF_POINTER_RULE = (
    "a source reference whose target is a page this curation removed keeps its path and loses "
    "the pointer, because the target is gone for a recorded reason and the path is the source "
    "the page really cites"
)

SOURCE_PAGE_RULE = (
    "a page a client's curation file imports from a recorded source reader is written by that "
    "reader: a slug this bundle already carries keeps its type and title and takes the body, the "
    "dates, the claim kind and the source references the reader records, and a slug it does not "
    "carry is added as proposed; a reader's section extends a page only by being appended to a "
    "body that does not already end with it, and an edge it records is added only when this "
    "bundle does not already carry that exact row. The digest the import expects, the authoring "
    "and copy dates, the commits where the source has any, and the relationship the client "
    "states between itself and a rival are supplied in that file and checked against the bytes: "
    "a source is read from the one root the file names, and nothing about provenance is "
    "inferred from the file, its timestamp or its location"
)
ORPHANED_ANCHOR_RULE = (
    "a link row whose anchor was the words of a sentence an import replaced stops being a "
    "pointer: the anchor is no longer on the page, so the row goes with the sentence and the "
    "count is recorded, because a link that reads as a citation and resolves to nothing is "
    "worse than no link"
)

#: The readers this module knows by name, the way ``runner.py`` knows its source kinds by name.
#: A client's curation file names one of these; it can never name a dotted path or a callable,
#: and every reader here is a leaf module so no import cycle can form through this table.
SOURCE_READERS: Mapping[str, Any] = {
    "battle_card_reader": battle_card_reader.read,
}

#: The fixture in the client's own directory that records what its migration misfiled
#: (``retype``: ``{slug: (from_type, to_type)}``) and what it produced that is not knowledge
#: (``drop_types``: ``{page_type: reason}``, ``drop``: ``{slug: reason}``). Data, not code,
#: for the same reason every other per-client
#: table is: a slug is *this* client's page, the same word in another bundle is another page,
#: and a rule that crossed that line would retype a stranger or delete one. The retype pair is
#: ``(from_type, to_type)`` so a page a person has since retyped is refused rather than
#: overwritten: a misfiled page is a filing question, and a person's later decision outranks
#: a recorded rule.
CURATION_FIXTURE = "bundle_curation"


def _recorded_mapping(client: str, key: str, shape: str) -> Mapping[str, Any]:
    """One recorded section of this client's curation file, or none when it has no file.

    A file that exists but omits the section is broken, never a silent no-op: ``retype`` and
    ``drop`` are each statements a person makes about a client's pages, and an explicit empty
    mapping is how that person says there are none.
    """

    try:
        payload = load_client_fixture(client, CURATION_FIXTURE)
    except ClientFixtureError as error:
        raise BundleCurationError(str(error)) from error
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise BundleCurationError(
            f"{CURATION_FIXTURE}.yaml for client {client!r} must be a mapping, not "
            f"{type(payload).__name__}"
        )
    if key not in payload:
        raise BundleCurationError(
            f"{CURATION_FIXTURE}.yaml for client {client!r} carries no {key!r} mapping; a file "
            "that records nothing is not the same as a client with no recorded rules"
        )
    # An explicit ``{}`` is a real answer — this client records none — and an absent, null,
    # empty-string or list value is a broken file, never a silent no-op.
    recorded = payload[key]
    if not isinstance(recorded, Mapping):
        raise BundleCurationError(
            f"{CURATION_FIXTURE}.yaml for client {client!r} must carry a {key!r} mapping of "
            f"{shape}, not {type(recorded).__name__}"
        )
    return recorded


def drop_rules(client: str) -> dict[str, str]:
    """The pages this client's file records as junk, as ``{slug: reason}``.

    The reason is required, not optional: the value of the list is that a reader can tell
    why a page the migration produced is not in the bundle, and "not knowledge" with no why
    is the kind of record a later reader deletes.
    """

    recorded = _recorded_mapping(client, "drop", "slug -> reason")
    rules: dict[str, str] = {}
    for slug, reason in recorded.items():
        rules[str(slug)] = _drop_reason(client, str(slug), reason)
    return rules


def _drop_reason(client: str, subject: str, reason: Any) -> str:
    """One recorded reason, refused when it is not a sentence a reader can act on."""

    if not isinstance(reason, str) or not reason.strip():
        raise BundleCurationError(
            f"{CURATION_FIXTURE}.yaml for client {client!r} records {subject!r} with "
            f"{reason!r}; a drop rule says why the page is not knowledge"
        )
    return reason.strip()


def drop_type_rules(client: str) -> dict[str, str]:
    """The page types this client's file records as junk, as ``{page_type: reason}``.

    A type outside the 27 catalog keys is a page the product does not file as a business
    page — ``business_pages.brain_type_for`` says so, and the review queue lists it as
    "other". Whether such a page belongs in a *bundle* is a decision about one client's
    migration, so the decision is data here and the code never names a type: this module only
    refuses a page whose type the file does not mention.
    """

    recorded = _recorded_mapping(client, "drop_types", "page_type -> reason")
    rules: dict[str, str] = {}
    for page_type, reason in recorded.items():
        key = str(page_type).strip()
        if key in PAGE_CATALOG:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records {key!r} as a dropped "
                "type, but it is one of the 27 catalog types: a page the product can file is "
                "not junk, and dropping it is a person's decision this rule cannot express"
            )
        rules[key] = _drop_reason(client, key, reason)
    return rules


def retype_rules(client: str) -> dict[str, tuple[str, str]]:
    """The retype rules recorded for one client, or none when it has no such fixture."""

    recorded = _recorded_mapping(client, "retype", "slug -> [from_type, to_type]")
    rules: dict[str, tuple[str, str]] = {}
    for slug, pair in recorded.items():
        if not isinstance(pair, list) or len(pair) != 2:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records {slug!r} as {pair!r}; "
                "a rule is [from_type, to_type]"
            )
        from_type, to_type = (str(part or "").strip() for part in pair)
        if not from_type or not to_type:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records {slug!r} with an empty "
                "type; a rule names both the type it was and the type the page is"
            )
        rules[str(slug)] = (from_type, to_type)
    return rules


def _recorded_list(client: str, key: str, shape: str) -> list[Any]:
    """One recorded list section of this client's curation file, or none when it has no file.

    The list counterpart of :func:`_recorded_mapping`, with the same strictness: a file that
    exists but omits the section is broken rather than an empty answer, and an explicit ``[]``
    is how a person says this client records none.
    """

    try:
        payload = load_client_fixture(client, CURATION_FIXTURE)
    except ClientFixtureError as error:
        raise BundleCurationError(str(error)) from error
    if payload is None:
        return []
    if not isinstance(payload, Mapping):
        raise BundleCurationError(
            f"{CURATION_FIXTURE}.yaml for client {client!r} must be a mapping, not "
            f"{type(payload).__name__}"
        )
    if key not in payload:
        raise BundleCurationError(
            f"{CURATION_FIXTURE}.yaml for client {client!r} carries no {key!r} list; a file "
            "that records nothing is not the same as a client with no recorded rules"
        )
    recorded = payload[key]
    if not isinstance(recorded, list):
        raise BundleCurationError(
            f"{CURATION_FIXTURE}.yaml for client {client!r} must carry a {key!r} list of "
            f"{shape}, not {type(recorded).__name__}"
        )
    return list(recorded)


#: The keys one added page records, as a closed set. An entry that could carry ``status``
#: would let a fixture accept a page, and no fixture is a person; an entry that could carry
#: ``page_group`` would let it contradict the product's own derivation for its type.
#: The keys one added page records, plus the one optional field below. ``last_verified`` is
#: deliberately absent: the spec defines it as when a *person or a trusted source* last
#: confirmed the page, and a curation is neither, so a page the file writes is never stamped
#: fresh. A page counts fresh only after someone accepts it.
_ADDED_PAGE_KEYS = frozenset(
    {"page_type", "title", "body", "as_of", "review_ttl", "source_refs", "reason"}
)

#: The one optional field an added page may record: the slugs it replaces. The bundle format
#: refuses ``supersedes`` on a page (``brain_bundle``: "a bundle cannot assert it"), so the
#: relation is recorded in ``provenance.supersessions`` instead, where the second-load plan
#: can read it and a person can act on it.
_ADDED_PAGE_OPTIONAL_KEYS = frozenset({"supersedes", "conflicts_with"})

#: A slug the bundle can carry. ``brain_bundle`` refuses the same shape at load time; the
#: curation validates it here so a bad entry is named by the rule that wrote it.
_SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")

#: One reader page record: every key required, nothing else allowed. The reader is a leaf
#: module and its record is the contract this module validates, so a key it invents is refused
#: here rather than written into the bundle.
_READER_PAGE_KEYS = frozenset(
    {
        "slug",
        "page_type",
        "title",
        "body",
        "as_of",
        "review_ttl",
        "confidence",
        "last_verified",
        "source_refs",
        "reason",
    }
)

#: The fields a reader page may set on a page this bundle already carries. Its type, title,
#: folder, visibility, roles and facets are the bundle's, not the reader's: a reader that could
#: retype or rename an existing page would be a migration, not an import.
_READER_PAGE_APPLIED = (
    "body",
    "as_of",
    "review_ttl",
    "confidence",
    "last_verified",
    "source_refs",
)


def enforced_rules(client: str) -> dict[str, dict[str, Any]]:
    """The rules an engine enforces, as ``{rule: {owners: [path], restated_as: [phrase]}}``.

    This section is the rule list as data, and it exists so three things can be checked
    against one table instead of three copies of prose: the pointer page must name every rule
    here, with the owner paths here, and no kept page may carry one of the ``restated_as``
    phrases — the exact words the Brain's own copy of that rule used, so a copy that comes
    back is caught rather than read.

    The module reads it for the lint and the tests read it directly; :func:`curate_document`
    never applies it, because it decides nothing about the document. It is data all the same:
    a rule is enforced in *this* repository, at a path that is this repository's, and a
    fixture is where a client's migration says so.
    """

    recorded = _recorded_mapping(client, "enforced_rules", "rule -> owners/restated_as")
    rules: dict[str, dict[str, Any]] = {}
    for name, entry in recorded.items():
        rule = str(name).strip()
        if not rule:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records an enforced rule with "
                "no name; the rule name is what the pointer page lists"
            )
        if not isinstance(entry, Mapping):
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the rule {rule!r} as "
                f"{entry!r}; a rule is a mapping of owners and restated_as phrases"
            )
        owners = entry.get("owners")
        if not isinstance(owners, list) or not owners:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the rule {rule!r} "
                "without owners; a rule stays with the code that enforces it"
            )
        paths = [_owner_path(client, rule, owner) for owner in owners]
        restated = entry.get("restated_as")
        if "restated_as" not in entry or not isinstance(restated, list):
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the rule {rule!r} "
                "without a restated_as list; an empty list is how it says the Brain held no "
                "copy of this one"
            )
        phrases = []
        for phrase in restated:
            if not isinstance(phrase, str) or not phrase.strip():
                raise BundleCurationError(
                    f"{CURATION_FIXTURE}.yaml for client {client!r} records the rule "
                    f"{rule!r} with {phrase!r} as a restatement; a phrase is the words a copy "
                    "used"
                )
            phrases.append(phrase.strip())
        rules[rule] = {"owners": paths, "restated_as": phrases}
    return rules


def _owner_path(client: str, rule: str, owner: Any) -> str:
    """One owner path, refused when it is not a path this repository can resolve."""

    if not isinstance(owner, str) or not owner.strip():
        raise BundleCurationError(
            f"{CURATION_FIXTURE}.yaml for client {client!r} records {owner!r} as an owner of "
            f"the rule {rule!r}; an owner is a repository path"
        )
    path = owner.strip()
    if path.startswith("/") or ".." in path.split("/"):
        raise BundleCurationError(
            f"{CURATION_FIXTURE}.yaml for client {client!r} records {path!r} as an owner of "
            f"the rule {rule!r}; an owner path is inside this repository"
        )
    return path


def added_pages(client: str) -> dict[str, dict[str, Any]]:
    """The pages this client's file adds, as ``{slug: {page_type, title, body, …}}``.

    A page is added when the knowledge is a pointer or a definition the migration never wrote
    — the engine-rule pointer is the case this section exists for. The entry is validated
    here, strictly, because the curation writes it into the bundle: a type the product cannot
    file, an empty body, a slug the product cannot carry, a missing reason or a recorded
    status is refused rather than written.
    """

    recorded = _recorded_mapping(client, "add_pages", "slug -> page")
    pages: dict[str, dict[str, Any]] = {}
    for slug, entry in recorded.items():
        key = str(slug).strip()
        if not _SLUG_PATTERN.fullmatch(key):
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r}; a slug "
                "is lowercase letters, digits and hyphens"
            )
        if not isinstance(entry, Mapping):
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the added page "
                f"{key!r} as {entry!r}; an added page is a mapping"
            )
        unknown = sorted(set(entry) - _ADDED_PAGE_KEYS - _ADDED_PAGE_OPTIONAL_KEYS)
        missing = sorted(_ADDED_PAGE_KEYS - set(entry))
        if unknown or missing:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the added page "
                f"{key!r} with unknown={unknown} missing={missing}; an added page records "
                "its type, title, body, dates, sources and reason and nothing else, because "
                "no fixture decides a page's status or behaviour"
            )
        page_type = str(entry["page_type"] or "").strip()
        if page_type not in PAGE_CATALOG:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} as "
                f"{page_type!r}, which is not one of the 27 catalog types; the curation adds "
                "business pages, and a legacy type is a client's migration artefact"
            )
        title = str(entry["title"] or "").strip()
        if not title:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} with no "
                "title; a reader finds a page by its title"
            )
        body = entry["body"]
        if not isinstance(body, str) or not body.strip():
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} with "
                "an empty body; a page with nothing to read is not knowledge"
            )
        as_of = str(entry["as_of"] or "").strip()
        try:
            datetime.fromisoformat(as_of)
        except ValueError as error:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} with "
                f"as_of {as_of!r}, which is not an ISO timestamp; when a page was written is "
                "data, not the day the curation ran"
            ) from error
        review_ttl = entry["review_ttl"]
        if not isinstance(review_ttl, int) or isinstance(review_ttl, bool) or review_ttl < 1:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} with "
                f"review_ttl {review_ttl!r}; a page the Brain holds as a pointer needs the "
                "window it must be re-read inside"
            )
        source_refs = entry["source_refs"]
        if not isinstance(source_refs, list) or not source_refs:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} with no "
                "source references; every fact on a page has a source a human can check"
            )
        for reference in source_refs:
            if not isinstance(reference, Mapping):
                raise BundleCurationError(
                    f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} "
                    f"with {reference!r} as a source reference; a reference is an object"
                )
        conflicts = entry.get("conflicts_with")
        if conflicts is not None:
            if not isinstance(conflicts, list) or not conflicts:
                raise BundleCurationError(
                    f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} with "
                    f"{conflicts!r} as conflicts_with; a page that records a disagreement names "
                    "the pages it disagrees with"
                )
            for target in conflicts:
                if not isinstance(target, str) or not _SLUG_PATTERN.fullmatch(target.strip()):
                    raise BundleCurationError(
                        f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} "
                        f"disagreeing with {target!r}; the other side of a conflict is a page "
                        "slug"
                    )
                if target.strip() == key:
                    raise BundleCurationError(
                        f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} "
                        "disagreeing with itself; a conflict needs another page"
                    )
        replaces = entry.get("supersedes")
        if replaces is not None:
            if not isinstance(replaces, list) or not replaces:
                raise BundleCurationError(
                    f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} with "
                    f"{replaces!r} as supersedes; a replacement names the pages it replaces"
                )
            for replaced in replaces:
                if not isinstance(replaced, str) or not replaced.strip():
                    raise BundleCurationError(
                        f"{CURATION_FIXTURE}.yaml for client {client!r} adds the page {key!r} "
                        f"replacing {replaced!r}; a page slug is text"
                    )
        pages[key] = {
            "page_type": page_type,
            "title": title,
            "body": body,
            "as_of": as_of,
            "review_ttl": review_ttl,
            # Not stamped: the spec's last_verified is when a person or a trusted source
            # confirmed the page, and this module is neither.
            "last_verified": None,
            "source_refs": [dict(reference) for reference in source_refs],
            "reason": _drop_reason(client, key, entry["reason"]),
            "supersedes": [str(replaced).strip() for replaced in replaces or ()],
            "conflicts_with": [str(target).strip() for target in conflicts or ()],
        }
    return pages


def body_replacements(client: str) -> dict[str, dict[str, Any]]:
    """The bodies this client's file replaces, as ``{slug: {body, reason, sources, review_ttl}}``.

    ``sources`` is optional and ``None`` when the entry does not name it: a body repair keeps
    the page's own provenance, and only an entry that says where the new text came from
    replaces the references. ``review_ttl`` is optional and ``None`` when the entry does not
    name it: a replacement that rewrites a page into a rule with a freshness window has to
    record that window, because the page it replaces carried none, and a window the fixture
    cannot write is a window a reviewer has to add by hand. It is never a verification date:
    ``last_verified`` stays null until a person accepts the page. The body is the data, never a
    hand edit of the bundle, so a reviewer can see the text, the sources, the window and the
    reason in one diff.
    """

    recorded = _recorded_mapping(client, "replace_body", "slug -> body/reason")
    rules: dict[str, dict[str, Any]] = {}
    for slug, entry in recorded.items():
        key = str(slug).strip()
        if not isinstance(entry, Mapping):
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the body replacement "
                f"for {key!r} as {entry!r}; a replacement is a mapping of body and reason"
            )
        unknown = sorted(
            set(entry) - {"body", "sources", "reason", "review_ttl", "confidence"}
        )
        if unknown:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the body replacement "
                f"for {key!r} with unknown={unknown}; a replacement carries body, reason and, "
                "when it names them, sources and a review window"
            )
        body = entry.get("body")
        if not isinstance(body, str) or not body.strip():
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the body replacement "
                f"for {key!r} with no body; the text is the rule"
            )
        sources = entry.get("sources")
        if sources is not None:
            if not isinstance(sources, list) or not sources:
                raise BundleCurationError(
                    f"{CURATION_FIXTURE}.yaml for client {client!r} records the body "
                    f"replacement for {key!r} with {sources!r} as sources; a replacement "
                    "names the sources it came from, or omits them and keeps the page's own"
                )
            for reference in sources:
                if not isinstance(reference, Mapping):
                    raise BundleCurationError(
                        f"{CURATION_FIXTURE}.yaml for client {client!r} records a source "
                        f"reference for {key!r} that is {reference!r}, not an object"
                    )
        review_ttl = entry.get("review_ttl")
        if review_ttl is not None and (
            isinstance(review_ttl, bool) or not isinstance(review_ttl, int) or review_ttl <= 0
        ):
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the body replacement "
                f"for {key!r} with review_ttl={review_ttl!r}; a window is a positive whole "
                "number of days"
            )
        confidence = entry.get("confidence")
        if confidence is not None:
            confidence = str(confidence or "").strip()
            if confidence not in CONFIDENCE_LEVELS:
                raise BundleCurationError(
                    f"{CURATION_FIXTURE}.yaml for client {client!r} records the body "
                    f"replacement for {key!r} at confidence {entry.get('confidence')!r}; a "
                    f"page's confidence is one of {', '.join(CONFIDENCE_LEVELS)}"
                )
            # ``human-stated`` is a person's act, and a fixture is not a person: the same rule
            # that stops this module stamping ``last_verified``. A file may say a page rests on
            # the machine's reading or on nothing confirmed; only a reviewer may say a human
            # said it.
            if confidence == "human-stated":
                raise BundleCurationError(
                    f"{CURATION_FIXTURE}.yaml for client {client!r} records the body "
                    f"replacement for {key!r} as human-stated; a file cannot say a person "
                    "confirmed a page, so a curation records unverified or agent-inferred "
                    "and a reviewer records the rest"
                )
        rules[key] = {
            "body": body,
            "reason": _drop_reason(client, key, entry.get("reason")),
            "sources": [dict(reference) for reference in sources] if sources else None,
            "review_ttl": review_ttl,
            "confidence": confidence,
        }
    return rules


def moved_claims(client: str) -> list[dict[str, Any]]:
    """The claims this client's file moves, as ``[{from, to, text, reason}]``.

    A claim names its page, so a claim the migration filed on the wrong page is moved rather
    than copied or rewritten: the text, its ``source_ref``, its ``observed_at`` and its
    status all travel, and the entry records which page it belongs to and why. The claim is
    matched by its exact text, because the text is what a reader can find.

    ``from`` is one page or a list of them. A list is how a file records a claim this curation
    has already moved once — the earlier pass left it on a page the migration never wrote it
    to — without the rule having to be rewritten for the pass it happens to run on: the claim
    is taken from whichever named page carries it, and two carriers are refused because that
    is a copy, not a move.
    """

    recorded = _recorded_list(client, "move_claims", "claim move")
    moves: list[dict[str, Any]] = []
    for entry in recorded:
        if not isinstance(entry, Mapping):
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records {entry!r} as a claim "
                "move; a move is a mapping of from, to, text and reason"
            )
        unknown = sorted(set(entry) - {"from", "to", "text", "reason"})
        missing = sorted({"from", "to", "text", "reason"} - set(entry))
        if unknown or missing:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records a claim move with "
                f"unknown={unknown} missing={missing}; a move names the page it leaves, the "
                "page it joins, the claim text and the reason"
            )
        raw_from = entry["from"]
        origins = raw_from if isinstance(raw_from, list) else [raw_from]
        sources = [str(origin or "").strip() for origin in origins]
        if not sources or not all(sources):
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records a claim move with an "
                "empty page"
            )
        target = str(entry["to"] or "").strip()
        text = str(entry["text"] or "").strip()
        if not target or not text:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records a claim move with an "
                "empty page or an empty claim text"
            )
        moves.append(
            {
                "from": sources,
                "to": target,
                "text": text,
                "reason": _drop_reason(client, text[:60], entry["reason"]),
            }
        )
    return moves


#: A page slug whose first segment says what kind of page it is. The migration's rule pages
#: all carry it, and four of them were typed ``talk-track``; the lint reads the convention
#: that the data already follows rather than inventing one.
_RULE_SLUG_PREFIX = "p-"


class BundleCurationError(Exception):
    """The document cannot be curated without discarding content a person must decide on."""


def normalized_slug(slug: str) -> str:
    """A slug with its punctuation and case removed: the shape two twins share."""

    return re.sub(r"[^a-z0-9]", "", str(slug).lower())


def normalized_body(body: str) -> str:
    """A body with its punctuation, whitespace and case removed: the shape two copies share."""

    return re.sub(r"[^a-z0-9]", "", str(body or "").lower())


def _blank_contact_scrape(page: Mapping[str, Any]) -> bool:
    """A contact record captured with nothing in it, filed as customer proof."""

    if page.get("page_type") != "customer-proof":
        return False
    try:
        payload = json.loads(str(page.get("body") or ""))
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


def literal_container(body: Any) -> list[Any] | dict[str, Any] | set[Any] | tuple[Any, ...] | None:
    """The container a body is *written as*, or ``None`` when the body is text.

    The migration reader wrote a multi-line section through ``str()`` on a list, so a body
    arrived as ``"['…', '…']"``: valid Python, readable by a program, unreadable to the
    reviewer the page exists for. Only a body that *opens* as a container is parsed, so prose
    that merely mentions a bracket is left alone; a body that opens as one and does not parse
    is prose too.
    """

    text = str(body or "").strip()
    if text[:1] not in ("[", "{", "("):
        return None
    for parse in (ast.literal_eval, json.loads):
        try:
            value = parse(text)
        except (SyntaxError, TypeError, ValueError):
            continue
        if isinstance(value, (list, tuple, dict, set)):
            return value
    return None


def _bulleted(body: Any) -> str | None:
    """A serialised section as bullets, or ``None`` when the body is already prose."""

    container = literal_container(body)
    if container is None:
        return None
    if not isinstance(container, list):
        # A mapping, a set or a tuple is data the reader handed on, not a section of prose;
        # converting a set would also order it by hash and change the digest run to run.
        raise BundleCurationError(
            f"a body is a serialised {type(container).__name__}, not a list of lines: a "
            "person decides what it meant, the curation does not guess"
        )
    items = []
    for item in container:
        if not isinstance(item, str) or not item.strip():
            raise BundleCurationError(
                f"a serialised body carries an element that is not text ({item!r}); a "
                "person decides what it meant"
            )
        items.append(f"- {item.strip()}")
    if not items:
        raise BundleCurationError(
            "a serialised body carries no element; a person decides what it was"
        )
    return "\n".join(items)


#: The clause in ``provenance.curation`` that states what the curation *did* to the file, as
#: distinct from the rules it applied. A later pass appends to it instead of replacing it, so
#: the file never claims that the duplicates and blank scrapes an earlier pass removed were
#: never there — a re-export is uncurated, and this file is not.
_RECORDED_FACTS = "this file: "


def _recorded_facts(provenance: Mapping[str, Any]) -> str | None:
    """What an earlier curation recorded about this file, without the rules it applied."""

    _rules, marker, tail = str(provenance.get("curation") or "").rpartition(_RECORDED_FACTS)
    return tail.strip() if marker and tail.strip() else None


def _run_facts(
    *,
    duplicates: Mapping[str, str],
    collapsed_links: int,
    dropped_links: int,
    blanks: Set[str],
    dropped: Mapping[str, Mapping[str, str]],
    uncataloged: Set[str],
    rewritten: Sequence[str],
    repaired: Sequence[str],
    retyped: Sequence[str],
    written_out: Sequence[str],
    replaced: Sequence[str],
    added: Sequence[str],
    conflict_links: int,
    moved: Sequence[Mapping[str, str]],
    retargeted: Sequence[Mapping[str, str]],
    supersessions: Mapping[str, Sequence[str]],
    source_pages_added: int,
    source_pages_replaced: int,
    source_pages_extended: int,
    source_links_added: int,
    source_links_dropped: int,
    include_zeroes: bool,
) -> str:
    """What one pass did. ``include_zeroes`` because a first pass must say it dropped none.

    The first curation of a document reports every count, zero or not, so a reader can tell a
    rule that found nothing from a rule that never ran. A later pass reports only what it
    changed, and a pass that changed nothing is not recorded at all — which is what keeps a
    second curation of the shipped file a no-op rather than a growing sentence.
    """

    facts: list[str] = []
    for counted, clause in (
        (len(duplicates), f"{len(duplicates)} duplicate page(s) removed"),
        (
            collapsed_links,
            f"{collapsed_links} link row(s) collapsed onto the kept page's own row",
        ),
        (dropped_links, f"{dropped_links} link row(s) dropped with a removed page"),
        (len(blanks), f"{len(blanks)} blank customer-proof page(s) removed"),
        (
            len(dropped),
            f"{len(dropped)} page(s) dropped by rule ({len(uncataloged)} by page type, "
            f"{len(dropped) - len(uncataloged)} named in {CURATION_FIXTURE}.yaml)",
        ),
    ):
        if include_zeroes or counted:
            facts.append(clause)
    if include_zeroes or repaired:
        facts.append(f"body repaired for {', '.join(sorted(repaired)) or 'nothing'}")
    if retyped:
        facts.append(f"{len(retyped)} page(s) retyped")
    if written_out:
        facts.append(f"{len(written_out)} serialised body(ies) written out as bullets")
    if include_zeroes or replaced:
        facts.append(f"{len(replaced)} body(ies) replaced from a cited source")
    if include_zeroes or added:
        facts.append(f"{len(added)} page(s) added as proposals")
    if include_zeroes or supersessions:
        facts.append(f"{len(supersessions)} supersession(s) recorded for the added pages")
    if include_zeroes or conflict_links:
        facts.append(f"{conflict_links} conflict link(s) recorded for the added pages")
    if include_zeroes or moved:
        facts.append(f"{len(moved)} claim(s) moved to the page it belongs to")
    if include_zeroes or retargeted:
        facts.append(
            f"{len(retargeted)} source reference(s) kept their path and lost a page pointer "
            "this curation removed"
        )
    if rewritten:
        facts.append(
            f"{len(rewritten)} page body(ies) rewritten to plain text where a wikilink named "
            "a dropped page"
        )
    for counted, clause in (
        (
            source_pages_added,
            f"{source_pages_added} page(s) written by a recorded source reader",
        ),
        (
            source_pages_replaced,
            f"{source_pages_replaced} page(s) rewritten from a recorded source reader",
        ),
        (
            source_pages_extended,
            f"{source_pages_extended} page(s) extended with a recorded reader's section",
        ),
        (
            source_links_added,
            f"{source_links_added} link row(s) added from a recorded source reader",
        ),
        (
            source_links_dropped,
            f"{source_links_dropped} link row(s) dropped because their anchor left the page",
        ),
    ):
        if include_zeroes or counted:
            facts.append(clause)
    return ", ".join(facts)


def lint_document(document: Mapping[str, Any]) -> list[str]:
    """Every way a bundle can be unusable to a reviewer, as readable findings.

    Run on the raw document rather than a parsed bundle: the parser refuses a repeated slug
    and a dangling link first, and the remaining rules are what shipped here unnoticed. It
    reads the document's client's recorded curation fixture, so a document whose client is
    not a valid slug is refused rather than linted: a finding about rules that could not be
    read would be a guess.

    Three of the rules are what the trim leaves behind: no page outside the 27 catalog types,
    no wikilink in a kept body that names no page, and no recorded drop rule whose page the
    document still carries. The existing link-endpoint finding covers the fourth: an edge to
    a page this bundle does not carry.
    """

    pages = list(document["pages"])
    links = list(document["links"])
    slugs = [str(page["slug"]) for page in pages]
    known = set(slugs)
    findings: list[str] = []

    repeated = Counter(slugs)
    for slug in sorted(repeated):
        if repeated[slug] > 1:
            findings.append(f"two pages carry the slug {slug!r}")

    by_normalized_slug: dict[str, str] = {}
    for slug in slugs:
        other = by_normalized_slug.setdefault(normalized_slug(slug), slug)
        if other != slug:
            findings.append(
                f"slugs {other!r} and {slug!r} are the same page once punctuation and case "
                "are removed; a reviewer sees both"
            )

    by_normalized_body: dict[str, str] = {}
    for page in pages:
        slug = str(page["slug"])
        other = by_normalized_body.setdefault(normalized_body(page.get("body", "")), slug)
        if other != slug:
            findings.append(
                f"pages {other!r} and {slug!r} carry the same body; a reviewer sees it twice"
            )

    for link in links:
        for end in ("source", "target"):
            if link[end] not in known:
                findings.append(
                    f"link {link['source']!r} -> {link['target']!r} names {link[end]!r}, "
                    "which is not a page in this bundle"
                )

    rows = Counter(
        (link["source"], link["target"], link["anchor"], link["predicate"]) for link in links
    )
    for row in sorted(rows, key=lambda item: tuple(str(part) for part in item)):
        if rows[row] > 1:
            findings.append(
                f"the link {row[0]!r} -> {row[1]!r} ({row[2]!r}) is carried {rows[row]} times"
            )

    for page in pages:
        slug = str(page["slug"])
        for reference in page.get("source_refs") or ():
            target = reference.get("target")
            if target is not None and target not in known:
                findings.append(f"page {slug!r} cites page {target!r}, which is not in this bundle")
        for claim in page.get("claims") or ():
            scheme, _, value = str(claim.get("source_ref") or "").partition(":")
            if scheme in _PAGE_POINTER_SCHEMES and value not in known:
                findings.append(
                    f"a claim on {slug!r} points at page {value!r}, which is not in this bundle"
                )

    findings.extend(_filing_findings(pages, str(document.get("client") or "")))
    findings.extend(_trim_findings(pages, str(document.get("client") or "")))
    findings.extend(_curation_rule_findings(pages, document))
    findings.extend(_source_page_findings(pages, links, str(document.get("client") or "")))
    return findings


def _repository_root() -> Path:
    """This repository's root, from the module's own location: a rule owner is a repo path."""

    return Path(brain_bundle.__file__).resolve().parents[2]


def _source_page_findings(
    pages: Sequence[Mapping[str, Any]],
    links: Sequence[Mapping[str, Any]],
    client: str,
) -> list[str]:
    """Lint: a page a recorded reader writes must still carry that reader's text.

    The parallel of :func:`_curation_rule_findings` for the retype, drop and add rules. A page
    a person edited by hand after the import is not silently overwritten at the next
    regeneration, it is named here, so the disagreement is a decision instead of a diff nobody
    read. A client with no recorded reader has no finding, which is every client but one.
    """

    findings: list[str] = []
    try:
        rules = source_page_rules(client)
    except (BundleCurationError, ClientFixtureError) as exc:
        return [str(exc)]
    if not rules:
        return findings
    by_slug = {str(page["slug"]): page for page in pages}
    carried = {
        (str(link["source"]), str(link["target"]), str(link["anchor"]), link.get("predicate"))
        for link in links
    }
    for name in sorted(rules):
        try:
            result = _reader_pages(client, name, rules[name])
        except BundleCurationError as exc:
            findings.append(str(exc))
            continue
        if not _reader_applies(result, by_slug):
            continue
        for record in result.pages:
            slug = str(record["slug"])
            page = by_slug.get(slug)
            if page is None:
                findings.append(
                    f"the recorded reader {name!r} writes the page {slug!r}, which this bundle "
                    "does not carry; the reader was recorded in the file and never applied"
                )
                continue
            if str(page.get("body") or "") != str(record["body"]):
                findings.append(
                    f"page {slug!r} differs from the text the recorded reader {name!r} writes; "
                    "a person's edit is a decision, so record it in the reader or revert it"
                )
        for edge in result.links:
            key = (
                str(edge["source"]),
                str(edge["target"]),
                str(edge["anchor"]),
                edge.get("predicate"),
            )
            if key not in carried:
                findings.append(
                    f"the recorded reader {name!r} records the edge {key[0]!r} -> {key[1]!r} "
                    f"({key[2]!r}), which this bundle does not carry"
                )
    return findings


def _curation_rule_findings(
    pages: Sequence[Mapping[str, Any]], document: Mapping[str, Any]
) -> list[str]:
    """What the added, replaced and moved rules leave behind, and whether an owner resolves.

    Each finding is about **inconsistency**, not completeness, for the same reason the drop
    rules are: the document this sees may be a subset — a test fixture, a projection, a raw
    export before the curation ran — so a page a rule records may legitimately be absent. A
    page that is present and is *not* what the rule records is a rule that did not run, which
    is what a reviewer must never be left to discover in the product.

    The last rule is new with the pointer page: a ``source_refs`` entry marked
    ``link_type: rule_owner`` claims that a file in this repository enforces the rule, so a
    path this repository does not carry makes the pointer a dead claim rather than a pointer.
    """

    client = str(document.get("client") or "")
    by_slug = {str(page["slug"]): page for page in pages}
    recorded_drops = dict((document.get("provenance") or {}).get("dropped_pages") or {})
    dropped_rules = drop_rules(client)
    index = _page_index(pages, recorded=recorded_drops)
    gone = set(recorded_drops) - set(by_slug)
    findings: list[str] = []

    for slug, rule in body_replacements(client).items():
        page = by_slug.get(slug)
        if page is None:
            continue
        expected = _plain_dropped_wikilinks(rule["body"], index=index, dropped=gone)
        if str(page.get("body")) != expected:
            findings.append(
                f"page {slug!r} does not carry the body the recorded replacement writes; the "
                "rule did not run, or a person has since edited the page"
            )
        if rule["sources"] is not None and page.get("source_refs") != rule["sources"]:
            findings.append(
                f"page {slug!r} does not carry the source references the recorded "
                "replacement names"
            )
        if rule["review_ttl"] is not None and page.get("review_ttl") != rule["review_ttl"]:
            findings.append(
                f"page {slug!r} does not carry the review window the recorded replacement "
                "names; the rule did not run, or a person has since set another"
            )
        if rule["confidence"] is not None and page.get("confidence") != rule["confidence"]:
            findings.append(
                f"page {slug!r} does not carry the confidence {rule['confidence']!r} the "
                "recorded replacement names"
            )

    recorded_pages = added_pages(client)
    link_identities = {
        (str(link.get("source")), str(link.get("target")), str(link.get("anchor")))
        for link in document.get("links") or ()
    }
    for slug, spec in recorded_pages.items():
        for target in spec["conflicts_with"]:
            if slug not in by_slug or target not in by_slug:
                continue
            if (slug, target, CONFLICT_ANCHOR) not in link_identities:
                findings.append(
                    f"the recorded page {slug!r} records a conflict with {target!r} and this "
                    "bundle carries no conflict link between them; the relation is what a "
                    "reader follows, not a sentence they have to find"
                )
        for replaced in spec["supersedes"]:
            if replaced not in recorded_drops and replaced not in dropped_rules:
                findings.append(
                    f"the recorded page {slug!r} claims to replace {replaced!r}, which this "
                    "curation neither drops nor records as dropped; a supersession a reader "
                    "cannot follow is not a supersession"
                )
        page = by_slug.get(slug)
        if page is None:
            continue
        expected = _added_page(slug, spec, client=client)
        differing = [key for key in _ADDED_PAGE_COMPARED if page.get(key) != expected[key]]
        if differing:
            findings.append(
                f"page {slug!r} is not the page the recorded add rule writes (differs in "
                f"{', '.join(differing)}); the rule did not run, or a person has since edited "
                "the page"
            )

    for rule in moved_claims(client):
        for origin in rule["from"]:
            source = by_slug.get(origin)
            if source is None:
                continue
            if _carries(source, rule["text"]):
                findings.append(
                    f"page {origin!r} still carries the claim the recorded move sends to "
                    f"{rule['to']!r}"
                )

    root = _repository_root()
    for page in pages:
        slug = str(page["slug"])
        for reference in page.get("source_refs") or ():
            if not isinstance(reference, Mapping):
                continue
            if str(reference.get("link_type") or "") != "rule_owner":
                continue
            path = str(reference.get("path") or "")
            if not path or not (root / path).is_file():
                findings.append(
                    f"page {slug!r} points at the rule owner {path!r}, which this repository "
                    "does not carry; a pointer whose owner cannot be read is not a pointer"
                )
    return findings


def _trim_findings(pages: Sequence[Mapping[str, Any]], client: str) -> list[str]:
    """What the trim must leave: a typed page, and a body whose wikilinks still resolve.

    A page outside ``PAGE_CATALOG`` is a pre-catalog row: the loader can only carry it by
    declaring a legacy type, and a bundle from this curation carries none. A wikilink that
    names no page is what a dropped page leaves in a body that was not rewritten — the state
    this file shipped in before the trim. A recorded drop rule whose page is still here is a
    rule that did not run; the loader would carry the page and a reviewer would accept junk.

    A recorded rule that names no page at all is deliberately NOT a finding: a document this
    function sees may be a subset (a test fixture, a projection), so "this client records a
    rule" cannot mean "this document must account for it". That typo is caught against the
    shipped file instead — ``test_the_committed_file_records_every_page_the_trim_dropped``
    asserts every recorded slug is a key of the file's own ``provenance.dropped_pages``.
    """

    findings: list[str] = []
    index = _page_index(pages)

    for page in pages:
        slug = str(page["slug"])
        page_type = str(page.get("page_type") or "").strip()
        if page_type not in PAGE_CATALOG:
            findings.append(
                f"page {slug!r} carries the page type {page_type!r}, which is outside the 27 "
                "catalog types; a bundle carries only catalog types, and the curation drops a "
                "page whose type the client's file records or refuses one it does not"
            )
        reported: set[str] = set()
        for match in _WIKILINK.finditer(str(page.get("body") or "")):
            target = _wikilink_title(match.group(1))
            if _named_slugs(target, index) or target in reported:
                continue
            reported.add(target)
            findings.append(
                f"page {slug!r} body carries a wikilink to {target!r}, which is not a page in "
                "this bundle; the curation rewrites a target it dropped to its own text and "
                "leaves one it did not, so a person decides this one"
            )

    present = {str(page["slug"]) for page in pages}
    for slug in sorted(drop_rules(client)):
        if slug in present:
            findings.append(
                f"the recorded drop rule for {slug!r} names a page this bundle still carries"
            )
    return findings


def _filing_findings(pages: Sequence[Mapping[str, Any]], client: str) -> list[str]:
    """What a page *is* against the type and behaviour it carries, and how its body reads.

    Four classes, all of them the misfilings and malformations this slice records: a body a
    program can read and a reviewer cannot; a recorded retype rule the data did not apply (or
    whose page is gone); a rule page still typed as a rep's words; and a page whose behaviour
    its own type contradicts, which the loader refuses at line level and a reviewer never
    sees.
    """

    findings: list[str] = []
    by_slug = {str(page["slug"]): page for page in pages}

    for page in pages:
        slug = str(page["slug"])
        container = literal_container(page.get("body", ""))
        if container is not None:
            shape = {dict: "mapping", set: "set", tuple: "tuple"}.get(
                type(container), "list"
            )
            findings.append(
                f"page {slug!r} body is a serialised {shape}, not prose; a reviewer reads "
                "brackets and quotes"
            )

        page_type = str(page.get("page_type") or "").strip()
        if page_type == "talk-track" and slug.startswith(_RULE_SLUG_PREFIX):
            findings.append(
                f"page {slug!r} is a talk-track whose slug says it is a rule; a standing rule "
                "is a guardrail, not something a rep says"
            )

        if page_type in PAGE_CATALOG:
            derived = PAGE_GROUPS.get(page_type)
            behaviour = str(page.get("page_group") or "").strip()
            if derived is not None and behaviour != derived:
                findings.append(
                    f"page {slug!r} records the behaviour {behaviour!r}; the product derives "
                    f"{derived!r} for the type {page_type!r}"
                )

    for slug, (from_type, to_type) in retype_rules(client).items():
        page = by_slug.get(slug)
        if page is None:
            findings.append(
                f"the recorded retype rule for {slug!r} names a page this bundle does not carry"
            )
            continue
        page_type = str(page.get("page_type") or "").strip()
        if page_type != to_type:
            findings.append(
                f"page {slug!r} carries the type {page_type!r}; the recorded retype rule "
                f"moves {from_type!r} to {to_type!r}"
            )
    return findings


def _duplicate_groups(pages: Sequence[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for page in pages:
        groups.setdefault(normalized_body(page.get("body", "")), []).append(page)
    return [group for group in groups.values() if len(group) > 1]


def _keep(page: Mapping[str, Any]) -> tuple[int, float, str]:
    """Order two twins: hyphen-clean first, then the later as_of, then the slug.

    A twin pair is the *same page* written twice; the clean slug is the one a person can
    retype, and the later ``as_of`` is the newer observation of the same content. Doing this
    by sort key rather than "keep the first" makes the outcome independent of file order.
    """

    slug = str(page["slug"])
    try:
        observed = datetime.fromisoformat(str(page["as_of"])).timestamp()
    except (TypeError, ValueError):
        observed = float("-inf")
    return (1 if "--" in slug else 0, -observed, slug)


def _drop_duplicates(
    pages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    removed: dict[str, str] = {}
    for group in _duplicate_groups(pages):
        bodies = {str(page.get("body")) for page in group}
        if len(bodies) != 1:
            slugs = sorted(str(page["slug"]) for page in group)
            raise BundleCurationError(
                f"pages {slugs} share a normalised body but not a byte-identical one; a "
                "person decides which text is right, the curation does not guess"
            )
        keep = sorted(group, key=_keep)[0]
        for page in group:
            if page is not keep:
                removed[str(page["slug"])] = str(keep["slug"])
    if not removed:
        return pages, removed
    kept = [page for page in pages if str(page["slug"]) not in removed]
    return kept, removed


def _drop_blank_customer_proof(
    pages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], set[str]]:
    dropped: set[str] = set()
    for page in pages:
        if not _blank_contact_scrape(page):
            continue
        if page.get("claims"):
            raise BundleCurationError(
                f"page {page['slug']!r} is a blank contact scrape that carries claims; a "
                "person decides what happens to them"
            )
        dropped.add(str(page["slug"]))
    if not dropped:
        return pages, dropped
    return [page for page in pages if str(page["slug"]) not in dropped], dropped


def _drop_pages(
    pages: list[dict[str, Any]],
    *,
    client: str,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]], set[str]]:
    """Drop the pages this client's file records as junk, keeping the reason for each.

    Two rules, both keyed on the client's own recording rather than on a list in this module:
    a page whose *type* the file names, and a page whose *slug* the file names. A page outside
    the 27 catalog types whose type the file does not name is refused instead of kept or
    dropped: the product can list such a page (the review queue does), so whether it belongs
    in this bundle is a decision about one client's migration, and silence is not a decision.

    Each drop keeps its reason, so ``provenance.dropped_pages`` says why a page the bundle
    does not carry is absent rather than leaving a reader to guess.
    """

    recorded_slugs = drop_rules(client)
    recorded_types = drop_type_rules(client)
    present = {str(page["slug"]) for page in pages}
    by_slug = {str(page["slug"]): page for page in pages}
    dropped: dict[str, dict[str, str]] = {}
    uncataloged: set[str] = set()

    def record(page: Mapping[str, Any], reason: str) -> None:
        dropped[str(page["slug"])] = {
            "title": str(page.get("title") or ""),
            "type": str(page.get("page_type") or ""),
            "reason": reason,
        }

    for page in pages:
        slug = str(page["slug"])
        page_type = str(page.get("page_type") or "").strip()
        if page_type in PAGE_CATALOG:
            continue
        reason = recorded_types.get(page_type)
        if reason is None:
            raise BundleCurationError(
                f"page {slug!r} carries the type {page_type!r}, which is outside the 27 "
                f"catalog types and is not recorded in {CURATION_FIXTURE}.yaml as a dropped "
                "type; a person decides whether it belongs in this bundle"
            )
        record(page, reason)
        uncataloged.add(slug)
    for slug, reason in recorded_slugs.items():
        if slug in present:
            record(by_slug[slug], reason)
            uncataloged.discard(slug)
    if not dropped:
        return pages, {}, uncataloged
    return [page for page in pages if str(page["slug"]) not in dropped], dropped, uncataloged


def _page_index(
    pages: Sequence[Mapping[str, Any]],
    *,
    recorded: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Every way a ``[[wikilink]]`` can name a page here: by slug and by title.

    Built from the document **before** the drops, and keyed the way
    :func:`~organization_knowledge.brain_links.resolve_wikilink` resolves one — the canonical
    slug of the text, or its title case-insensitively — the two keys
    :func:`~organization_knowledge.brain_links.resolve_wikilink` looks under, so the rewrite,
    the lint and the reader cannot disagree about what a body is pointing at (they can still
    disagree about an ambiguous target: the resolver refuses one, this rewrite leaves it
    alone). Two pages may share a title, so
    every key maps to the slugs that carry it and a target is only gone once all of them are.

    ``recorded`` adds the pages an earlier pass dropped, by the title it recorded for each.
    A later pass cannot see those pages, so without their titles a body that named one would
    look like a body pointing at nothing, and the repair that rewrote it would be re-applied
    on every pass.
    """

    by_slug: dict[str, list[str]] = {}
    by_title: dict[str, list[str]] = {}
    for page in pages:
        slug = str(page["slug"])
        by_slug.setdefault(slug, []).append(slug)
        title = _fold_title(page.get("title"))
        if title:
            by_title.setdefault(title, []).append(slug)
    for slug, entry in (recorded or {}).items():
        if not isinstance(entry, Mapping):
            raise BundleCurationError(
                f"the file's record of the page {slug!r} is {entry!r}, not its title, type "
                "and reason; a record a writer cannot read is not a record"
            )
        by_slug.setdefault(str(slug), []).append(str(slug))
        title = _fold_title(entry.get("title"))
        if title:
            by_title.setdefault(title, []).append(str(slug))
    return by_slug, by_title


def _fold_title(title: Any) -> str:
    """A title as the reader compares it: whitespace collapsed, case removed."""

    return " ".join(str(title or "").split()).casefold()


#: ``[[Title]]``, and ``[[Title|label]]``, which is how a reader writes the text under a
#: link. Only the target resolves; the label is what a person sees.
_WIKILINK = re.compile(r"\[\[([^\[\]]+)\]\]")


def _wikilink_title(text: str) -> str:
    return text.split("|", 1)[0].strip()


def _wikilink_words(text: str) -> str:
    """The text a reader sees: the label of a piped link, else the target itself."""

    target, _, label = text.partition("|")
    return label.strip() or target.strip()


def _named_slugs(
    text: str, index: tuple[Mapping[str, list[str]], Mapping[str, list[str]]]
) -> set[str]:
    """The slugs one wikilink target names, by the resolver's two keys."""

    by_slug, by_title = index
    found = set(by_slug.get(canonical_slug(text), ()))
    found.update(by_title.get(_fold_title(text), ()))
    return found


def _plain_dropped_wikilinks(
    body: str,
    *,
    index: tuple[Mapping[str, list[str]], Mapping[str, list[str]]],
    dropped: Set[str],
) -> str:
    """``body`` with every wikilink that named only dropped pages turned into its own text.

    The words are kept and only the brackets go, so the sentence a person read still reads as
    a sentence and an ``Evidence: [[Source: …]]`` footer still names its source. A target that
    still names a kept page is left alone, even where two pages shared that title. A target
    that names no page at all is left for the lint: the curation did not make that pointer
    dead, and a rewrite would erase the only sign that something is missing.
    """

    def replace(match: re.Match[str]) -> str:
        text = match.group(1)
        named = _named_slugs(_wikilink_title(text), index)
        if named and named <= dropped:
            return _wikilink_words(text)
        return match.group(0)

    return _WIKILINK.sub(replace, body)


def _rewrite_dangling_wikilinks(
    pages: list[dict[str, Any]],
    *,
    index: tuple[Mapping[str, list[str]], Mapping[str, list[str]]],
    dropped: Set[str],
) -> list[str]:
    """Rewrite each body that named a dropped page, and record the page as proposed."""

    rewritten: list[str] = []
    for page in pages:
        body = str(page.get("body") or "")
        if "[[" not in body:
            continue
        plain = _plain_dropped_wikilinks(body, index=index, dropped=dropped)
        if plain == body:
            continue
        page["body"] = plain
        # Acceptance described the sentence with the link in it; the rewrite is a proposal.
        page["status"] = "proposed"
        rewritten.append(str(page["slug"]))
    return rewritten


def _retype(
    pages: list[dict[str, Any]], client: str
) -> tuple[list[dict[str, Any]], list[str]]:
    """Apply this client's recorded retype rules as data plus the derived behaviour.

    ``page_group`` is written from :data:`~organization_knowledge.models.PAGE_GROUPS`, the
    same map ``brain_bundle`` refuses a catalog type against, so the retype cannot produce a
    page that loads with a behaviour its type contradicts. A client with no recorded rules
    gets no retype: a slug is this client's page, not a global name.
    """

    by_slug = {str(page["slug"]): page for page in pages}
    recorded = retype_rules(client)
    retyped: list[str] = []
    for slug in sorted(recorded):
        from_type, to_type = recorded[slug]
        page = by_slug.get(slug)
        if page is None:
            raise BundleCurationError(
                f"the recorded retype rule names {slug!r}, which is not a page in this "
                "bundle; a re-export that lost the page is a person's question, not a skip"
            )
        current = str(page.get("page_type") or "").strip()
        if current == to_type:
            continue
        if current != from_type:
            raise BundleCurationError(
                f"page {slug!r} carries the type {current!r}; the recorded rule retypes "
                f"{from_type!r} -> {to_type!r}, so a person has already decided this page and "
                "the curation does not overrule it"
            )
        if to_type not in PAGE_CATALOG:
            raise BundleCurationError(
                f"the retype rule for {slug!r} targets {to_type!r}, which is not a page type "
                "in the business catalog"
            )
        behaviour = PAGE_GROUPS.get(to_type)
        if behaviour is None:
            raise BundleCurationError(
                f"the product derives no behaviour for the retype target {to_type!r} of "
                f"{slug!r}"
            )
        page["page_type"] = to_type
        page["page_group"] = behaviour
        retyped.append(slug)
    return pages, retyped


#: What an added-page rule decides, and what it does not. The claims a page carries and its
#: status belong to other rules — a moved claim lands here, a rewrite proposes it — so the
#: fixed-point comparison covers only the fields this rule wrote. Compared on all of them,
#: a second pass would refuse its own first pass's page the moment a claim moved onto it.
_ADDED_PAGE_COMPARED = (
    "page_type",
    "title",
    "body",
    "as_of",
    "folder",
    "page_group",
    "confidence",
    "visibility",
    "review_ttl",
    "last_verified",
    "supersedes",
    "source_refs",
    "roles",
    "facets",
)


def _added_page(slug: str, spec: Mapping[str, Any], *, client: str) -> dict[str, Any]:
    """One recorded page as the document carries it, derived from the product's own maps.

    Everything an entry does not name is a default that is *not* a decision: the behaviour
    comes from :data:`~organization_knowledge.models.PAGE_GROUPS`, the status is ``proposed``
    because nobody has accepted a page a fixture wrote, the visibility is ``org`` because that
    is the only level a Brain read enforces, and the page starts with no claims — a claim is
    moved onto it by its own rule, with its own source.
    """

    return {
        "slug": slug,
        "page_type": spec["page_type"],
        "title": spec["title"],
        "body": spec["body"],
        "as_of": spec["as_of"],
        "folder": "",
        "page_group": PAGE_GROUPS[spec["page_type"]],
        "confidence": "",
        "visibility": "org",
        "review_ttl": spec["review_ttl"],
        "last_verified": None,
        "supersedes": "",
        "source_refs": [dict(reference) for reference in spec["source_refs"]],
        "roles": None,
        "facets": None,
        "claims": [],
        "status": "proposed",
        "author": {"kind": "system", "ref": f"migration:{client}"},
    }


def _add_pages(
    pages: list[dict[str, Any]],
    *,
    client: str,
    gone: Set[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Add the pages this client's file records, and refuse one a person has since edited.

    A page the rule adds is the rule's own record, so a second pass finds it unchanged and
    does nothing. A page the document carries with *other* data is a person's later decision
    about the same page, and overruling it silently is exactly what a curation must not do;
    it is refused, and a person records the new text in the file instead.

    A recorded supersession is checked the same way and for the same reason: a page that
    claims to replace a slug nothing in this pass removed, and nothing an earlier pass recorded
    as removed, is a relation a reader cannot follow, so it is refused rather than written into
    the provenance where the second-load plan would read it as fact.
    """

    recorded = added_pages(client)
    existing = {str(page["slug"]): page for page in pages}
    added: list[str] = []
    recorded_slugs = drop_rules(client)
    for slug in sorted(recorded):
        page = _added_page(slug, recorded[slug], client=client)
        for replaced in recorded[slug]["supersedes"]:
            # The file's own record counts as removal even when this document is a subset that
            # never carried the page: the rule is about what the client drops, not about what
            # one projection happens to hold.
            if replaced not in gone and replaced not in recorded_slugs:
                raise BundleCurationError(
                    f"the recorded page {slug!r} claims to replace {replaced!r}, which this "
                    "curation neither drops nor records as dropped; a supersession a reader "
                    "cannot follow is not a supersession"
                )
        carried = existing.get(slug)
        if carried is not None:
            if all(carried.get(key) == page[key] for key in _ADDED_PAGE_COMPARED):
                continue
            raise BundleCurationError(
                f"the recorded page {slug!r} is already in this bundle with other data; a "
                "person decided that page, and the curation does not overwrite it"
            )
        pages.append(page)
        existing[slug] = page
        added.append(slug)
    return pages, added


def _replace_bodies(
    pages: list[dict[str, Any]],
    *,
    client: str,
    index: tuple[Mapping[str, list[str]], Mapping[str, list[str]]],
    removed: Set[str],
) -> list[str]:
    """Write the bodies this client's file records, and propose each page that changed.

    The comparison is made against the replacement's plain-text form, exactly as the two body
    repairs are, so a replacement whose only difference is a dead wikilink is applied once and
    not on every pass. ``source_refs`` are replaced only when the entry names them: a body
    repair that says nothing about provenance keeps the page's own.
    """

    recorded = body_replacements(client)
    by_slug = {str(page["slug"]): page for page in pages}
    replaced: list[str] = []
    for slug in sorted(recorded):
        rule = recorded[slug]
        page = by_slug.get(slug)
        if page is None:
            raise BundleCurationError(
                f"the recorded body replacement names {slug!r}, which is not a page in this "
                "bundle; a page that survives its rule and is gone is a re-export a person "
                "has to look at, not a skip"
            )
        expected = _plain_dropped_wikilinks(rule["body"], index=index, dropped=removed)
        changed = False
        if str(page.get("body")) != expected:
            page["body"] = rule["body"]
            changed = True
        if rule["sources"] is not None and page.get("source_refs") != rule["sources"]:
            page["source_refs"] = [dict(reference) for reference in rule["sources"]]
            changed = True
        # A recorded window is written whether or not the text changed this pass, and it does
        # not propose the page: a freshness window is a review cadence, not the text a person
        # accepted. ``last_verified`` stays untouched for the same reason, in the other
        # direction — only a person confirms a page.
        if rule["review_ttl"] is not None and page.get("review_ttl") != rule["review_ttl"]:
            page["review_ttl"] = rule["review_ttl"]
        # A replacement may say how far the page's own facts have been confirmed. The one case
        # it exists for is a page whose text names something a person has not answered yet:
        # the words stay (they are where the value comes from), the confidence says unverified.
        if rule["confidence"] is not None and page.get("confidence") != rule["confidence"]:
            page["confidence"] = rule["confidence"]
            changed = True
        if not changed:
            continue
        # The snapshot's review state described the old text; a changed body is a proposal.
        page["status"] = "proposed"
        replaced.append(slug)
    return replaced


def _source_pages(
    pages: list[dict[str, Any]],
    links: list[dict[str, Any]],
    *,
    client: str,
    index: tuple[Mapping[str, list[str]], Mapping[str, list[str]]],
    removed: Set[str],
    replaced_before: Mapping[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Write and add the pages the recorded readers produce, and the edges they record.

    The caller **adopts the returned ``links`` list**: this rule removes rows, so a call site
    that kept its own reference would silently discard every drop.

    ``replaced_before`` is the caller's record of every body this pass already replaced, read
    *before* it changed: ``_replace_bodies`` returns slugs only, so ``curate_document``
    snapshots the bodies around that call and merges them in. Without it the orphan rule cannot
    see the ``replace_body`` pages, which is where four of this bundle's dropped anchors live.
    """

    rules = source_page_rules(client)
    by_slug = {str(page["slug"]): page for page in pages}
    facts = {
        "pages_added": 0,
        "pages_replaced": 0,
        "pages_extended": 0,
        "links_added": 0,
        "links_dropped": 0,
    }
    before = dict(replaced_before)
    for name in sorted(rules):
        result = _reader_pages(client, name, rules[name])
        if not _reader_applies(result, by_slug):
            # A document that carries none of the pages this reader writes is a projection or a
            # test fixture — the same subset case the drop and retype rules tolerate — so the
            # reader is not applied to it. The shipped file carries eight of them, and the lint
            # below names a recorded reader whose pages the file has lost.
            continue
        for record in sorted(result.pages, key=lambda page: page["slug"]):
            slug = str(record["slug"])
            carried = by_slug.get(slug)
            if carried is None:
                page = _imported_page(slug, record, client=client)
                pages.append(page)
                by_slug[slug] = page
                facts["pages_added"] += 1
                continue
            if str(carried.get("page_type")) != str(record["page_type"]):
                raise BundleCurationError(
                    f"the {name!r} reader calls {slug!r} a {record['page_type']!r} and this "
                    f"bundle carries it as {carried.get('page_type')!r}; a reader imports text, "
                    "it does not retype a page a person filed"
                )
            if any(carried.get(key) != _expected(record, key) for key in _READER_PAGE_APPLIED):
                before[slug] = str(carried.get("body") or "")
                for key in _READER_PAGE_APPLIED:
                    carried[key] = _expected(record, key)
                carried["status"] = "proposed"
                facts["pages_replaced"] += 1
            # a body may carry a wikilink to a page this pass dropped
            carried["body"] = _plain_dropped_wikilinks(
                str(carried["body"]), index=index, dropped=removed
            )
        facts["pages_extended"] += _extend_pages(by_slug, result.extend, name)
        facts["links_added"] += _add_reader_links(links, result.links, by_slug, name)
        links, dropped = _drop_orphaned_anchors(links, before, by_slug)
        facts["links_dropped"] += dropped
    return pages, links, facts


def _reader_applies(
    result: Any, by_slug: Mapping[str, Mapping[str, Any]]
) -> bool:
    """Whether this document is one the reader's pages belong to.

    A page a reader writes is applied when the document carries at least one of the pages the
    reader writes. ``curate_document`` is also called on projections and text fixtures, whose
    pages are a convenience subset of this client's; applying a whole source file to one would
    rewrite a document nobody asked about.
    """

    return any(str(page["slug"]) in by_slug for page in result.pages)


def source_page_rules(client: str) -> dict[str, dict[str, Any]]:
    """The recorded readers for this client, validated strictly.

    An entry names a ``reader`` from :data:`SOURCE_READERS`, the ``source`` path, the
    ``source_root`` it is read from (``repository`` or ``corpus``; ``repository`` when
    omitted), the ``reason`` a reviewer reads, the ``client_name`` the pages speak in, the
    file's own ``rules`` vocabulary, and its ``provenance``: the sha256 the import expects,
    ``authored_on``, ``copied_on``, an optional ``authored_commit``/``copied_commit``, the
    ``relationship`` sentence the competitor pages state, and the optional ``authored_in``
    and ``pricing_basis`` clauses of the dated pricing note. A file that names a reader this
    module does not know, a source path outside the root it names, an entry with no reason,
    or an entry with no provenance is refused: the section is what makes a whole file's pages
    land in a client's bundle, so nothing about it is inferred.
    """

    recorded = _recorded_mapping(client, "source_pages", "name -> reader/source/provenance")
    rules: dict[str, dict[str, Any]] = {}
    for name, entry in recorded.items():
        key = str(name).strip()
        if not isinstance(entry, Mapping):
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records {entry!r} as a source "
                "reader; an entry is a mapping of reader, source, reason, client_name and "
                "provenance"
            )
        unknown = sorted(
            set(entry)
            - {"reader", "source", "reason", "client_name", "rules", "provenance", "source_root"}
        )
        missing = sorted(
            {"reader", "source", "reason", "client_name", "provenance"} - set(entry)
        )
        if unknown or missing:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the source reader "
                f"{key!r} with unknown={unknown} missing={missing}"
            )
        reader = str(entry["reader"] or "").strip()
        if reader not in SOURCE_READERS:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} names the reader {reader!r}; "
                f"this module knows {sorted(SOURCE_READERS)} and nothing else, because a fixture "
                "selects a member of a closed set and never a callable"
            )
        source = str(entry["source"] or "").strip()
        if not source or source.startswith(("/", "~")) or ".." in source.split("/"):
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the source {source!r}; "
                "a source is a path relative to the root the entry names"
            )
        client_name = str(entry["client_name"] or "").strip()
        if not client_name:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the source reader "
                f"{key!r} with no client_name; the pages speak in the name the client's own "
                "source uses, and a reader names no client itself"
            )
        # The file's own vocabulary (its rivals, objection addresses and label words): data
        # the reader validates, so no reader carries one client's words in code.
        vocabulary = entry.get("rules") or {}
        if not isinstance(vocabulary, Mapping):
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the source reader "
                f"{key!r} with rules that are not a mapping"
            )
        # Which root the source is read from. A member of a closed set, recorded explicitly:
        # resolution never searches, and a corpus that is not configured is refused instead
        # of falling back to the checkout.
        source_root = str(entry.get("source_root", "repository") or "").strip()
        if source_root not in SOURCE_ROOTS:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the source reader "
                f"{key!r} with source_root {source_root!r}; a source is read from one of "
                f"{list(SOURCE_ROOTS)}"
            )
        # The source's identity and dates. Supplied, never derived: a digest describes bytes
        # and cannot say who wrote them, and whether a rival is a direct competitor is the
        # client's own statement about its market.
        try:
            provenance = SourceProvenance.from_mapping(entry["provenance"])
        except SourceProvenanceError as error:
            raise BundleCurationError(
                f"{CURATION_FIXTURE}.yaml for client {client!r} records the source reader "
                f"{key!r} with provenance it cannot use: {error}"
            ) from error
        rules[key] = {
            "reader": reader,
            "source": source,
            "source_root": source_root,
            "reason": _drop_reason(client, key, entry["reason"]),
            "client_name": client_name,
            "rules": vocabulary,
            "provenance": provenance,
        }
    return rules


def _reader_pages(client: str, name: str, rule: Mapping[str, Any]) -> Any:
    """Call one recorded reader and refuse anything its record shape does not allow."""

    read = SOURCE_READERS[rule["reader"]]
    try:
        path = resolve_source(
            rule["source"],
            source_root=rule["source_root"],
            repository_root=_repository_root(),
        )
    except ImportSourceError as error:
        raise BundleCurationError(
            f"the {name!r} reader's recorded source cannot be read: {error}"
        ) from error
    try:
        result = read(
            path,
            client=str(rule["client_name"]),
            rules=rule["rules"],
            provenance=rule["provenance"],
            recorded_path=rule["source"],
        )
    except SourceProvenanceError as error:
        raise BundleCurationError(
            f"the {name!r} reader refused its source: {error}"
        ) from error
    if str(result.source.get("path", "")) != rule["source"]:
        raise BundleCurationError(
            f"the {name!r} reader read {result.source.get('path')!r}, not the recorded "
            f"{rule['source']!r}; a bundle must be able to say which file it came from"
        )
    seen: dict[str, Mapping[str, Any]] = {}
    for record in result.pages:
        keys = frozenset(record)
        if keys != _READER_PAGE_KEYS:
            raise BundleCurationError(
                f"the {name!r} reader returned a page with unknown="
                f"{sorted(keys - _READER_PAGE_KEYS)} missing={sorted(_READER_PAGE_KEYS - keys)}; "
                "the record shape is the contract"
            )
        slug = str(record["slug"] or "").strip()
        if not _SLUG_PATTERN.fullmatch(slug):
            raise BundleCurationError(f"the {name!r} reader returned the slug {slug!r}")
        if slug in seen and dict(seen[slug]) != dict(record):
            raise BundleCurationError(
                f"the {name!r} reader returned two different pages for {slug!r}"
            )
        _validate_reader_page(client, name, record)
        seen[slug] = record
    # Validate the historical reader before projecting explicitly recorded editions.
    # Both import and lint consume this projection; neither may restore superseded text.
    replacements = body_replacements(client)
    pages = []
    for record in result.pages:
        effective = dict(record)
        replacement = replacements.get(str(record["slug"]))
        if replacement is not None:
            effective["body"] = replacement["body"]
            for field, target in (
                ("sources", "source_refs"),
                ("confidence", "confidence"),
                ("review_ttl", "review_ttl"),
            ):
                if replacement[field] is not None:
                    effective[target] = replacement[field]
        pages.append(effective)
    return battle_card_reader.BattleCardPages(
        source=result.source, pages=tuple(pages), links=result.links, extend=result.extend
    )


def _validate_reader_page(client: str, name: str, record: Mapping[str, Any]) -> None:
    """One reader page record, refused when the bundle could not carry what it says."""

    page_type = str(record["page_type"] or "").strip()
    if page_type not in PAGE_CATALOG:
        raise BundleCurationError(
            f"the {name!r} reader returned {record['slug']!r} as {page_type!r}, which is not one "
            "of the 27 catalog types"
        )
    if not str(record["title"] or "").strip():
        raise BundleCurationError(f"the {name!r} reader returned {record['slug']!r} with no title")
    if not isinstance(record["body"], str) or not record["body"].strip():
        raise BundleCurationError(f"the {name!r} reader returned {record['slug']!r} with no body")
    try:
        datetime.fromisoformat(str(record["as_of"]))
    except ValueError as error:
        raise BundleCurationError(
            f"the {name!r} reader returned {record['slug']!r} with as_of {record['as_of']!r}"
        ) from error
    ttl = record["review_ttl"]
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 1:
        raise BundleCurationError(
            f"the {name!r} reader returned {record['slug']!r} with review_ttl {ttl!r}"
        )
    if str(record["confidence"] or "").strip() not in CONFIDENCE_LEVELS:
        raise BundleCurationError(
            f"the {name!r} reader returned {record['slug']!r} with confidence "
            f"{record['confidence']!r}, which is not a confidence level"
        )
    if record["last_verified"] is not None:
        # A page a fixture writes is never verified: verification is a person accepting it, and
        # a reader that stamped a date here would make an unreviewed page pass a freshness check.
        raise BundleCurationError(
            f"the {name!r} reader returned {record['slug']!r} with last_verified "
            f"{record['last_verified']!r}; an imported page is verified by a person accepting it"
        )
    refs = record["source_refs"]
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)) or not refs:
        raise BundleCurationError(
            f"the {name!r} reader returned {record['slug']!r} with no source references"
        )
    for ref in refs:
        if not isinstance(ref, Mapping):
            raise BundleCurationError(
                f"the {name!r} reader returned {record['slug']!r} with {ref!r} as a source "
                "reference; a reference is an object"
            )
    if not str(record["reason"] or "").strip():
        raise BundleCurationError(
            f"the {name!r} reader returned {record['slug']!r} with no reason; the reason is the "
            "rule's justification for a reader of this code, not a page field"
        )


def _expected(record: Mapping[str, Any], key: str) -> Any:
    """The value one reader record says a page field is, copied so no caller aliases it."""

    value = record[key]
    if key == "source_refs":
        return [dict(reference) for reference in value]
    return value


def _imported_page(slug: str, record: Mapping[str, Any], *, client: str) -> dict[str, Any]:
    """One page this bundle did not carry, derived from the reader's record."""

    return {
        "slug": slug,
        "page_type": str(record["page_type"]),
        "title": str(record["title"]),
        "body": str(record["body"]),
        "as_of": str(record["as_of"]),
        "folder": "",
        "page_group": PAGE_GROUPS[str(record["page_type"])],
        "confidence": str(record["confidence"]),
        "visibility": "org",
        "review_ttl": int(record["review_ttl"]),
        "last_verified": None,
        "supersedes": "",
        "source_refs": [dict(reference) for reference in record["source_refs"]],
        "roles": None,
        "facets": None,
        "claims": [],
        "status": "proposed",
        "author": {"kind": "system", "ref": f"migration:{client}"},
    }


def _extend_pages(
    by_slug: Mapping[str, dict[str, Any]],
    recorded: Sequence[Mapping[str, Any]],
    name: str,
) -> int:
    """Append a section to a page that keeps its own body, and never rewrite it.

    ``positioning`` is the case: its paragraph came from the launch blueprints and a committed
    test pins it, so the reader adds one section after it instead of owning the page. The test
    is ``endswith``, so a second pass finds the page already extended and does nothing.
    """

    extended = 0
    for entry in recorded:
        slug = str(entry["slug"])
        section = str(entry["section"] or "").strip()
        page = by_slug.get(slug)
        if page is None:
            raise BundleCurationError(
                f"the {name!r} reader extends {slug!r}, which is not a page in this bundle"
            )
        if not section:
            raise BundleCurationError(f"the {name!r} reader extends {slug!r} with no section")
        body = str(page.get("body") or "")
        if body.rstrip().endswith(section):
            continue
        page["body"] = f"{body.rstrip()}\n\n{section}"
        page["status"] = "proposed"
        refs = list(page.get("source_refs") or [])
        for reference in entry.get("source_refs") or ():
            if dict(reference) not in refs:
                refs.append(dict(reference))
        page["source_refs"] = refs
        extended += 1
    return extended


def _add_reader_links(
    links: list[dict[str, Any]],
    recorded: Sequence[Mapping[str, Any]],
    by_slug: Mapping[str, Mapping[str, Any]],
    name: str,
) -> int:
    """Add each recorded edge once, and refuse an edge the bundle carries under another label."""

    carried = {
        (str(link["source"]), str(link["target"]), str(link["anchor"]), link.get("predicate"))
        for link in links
    }
    by_pair: dict[tuple[str, str], set[Any]] = {}
    for source, target, anchor, predicate in carried:
        by_pair.setdefault((source, target), set()).add(predicate)
    added = 0
    for edge in recorded:
        source, target = str(edge["source"]), str(edge["target"])
        anchor, predicate = str(edge["anchor"]), edge.get("predicate")
        for endpoint in (source, target):
            if endpoint not in by_slug:
                raise BundleCurationError(
                    f"the {name!r} reader records the edge {source!r} -> {target!r}, and "
                    f"{endpoint!r} is not a page in this bundle"
                )
        if (source, target, anchor, predicate) in carried:
            continue
        if (source, target) in by_pair:
            raise BundleCurationError(
                f"the {name!r} reader records {source!r} -> {target!r} as {anchor!r}, and this "
                "bundle already carries that pair under another label; two labels for one "
                "relation is a person's decision, not an import's"
            )
        links.append(
            {"source": source, "target": target, "anchor": anchor, "predicate": predicate}
        )
        carried.add((source, target, anchor, predicate))
        by_pair.setdefault((source, target), set()).add(predicate)
        added += 1
    return added


def _drop_orphaned_anchors(
    links: Sequence[dict[str, Any]],
    replaced_before: Mapping[str, str],
    by_slug: Mapping[str, Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Drop a link whose anchor was a sentence the import replaced.

    The anchor is the words a reader follows. Measured on this bundle: 12 rows point from a
    competitor page at a proxy page through "Single-family rental", "SFR proxy", "21,607
    companies" and two rivals' names. Those sentences are TAM bookkeeping or a competitor
    roll-call, so the import removes them and the row would name a pointer the page no longer
    makes. A row survives when its anchor's words are still on the page - which is why the two
    "Multifamily" rows stay: the replacement bodies are about multifamily portfolios.
    """

    kept: list[dict[str, Any]] = []
    dropped = 0
    for link in links:
        source = str(link["source"])
        anchor = str(link["anchor"]).casefold()
        before = replaced_before.get(source)
        if before is None or anchor not in before.casefold():
            kept.append(link)
            continue
        page = by_slug.get(source)
        if page is None:
            # the source page itself left the bundle: its links are a dropped endpoint's
            # problem, handled by the rewrite rule, not by this one.
            kept.append(link)
            continue
        if anchor in str(page.get("body") or "").casefold():
            kept.append(link)
            continue
        dropped += 1
    return kept, dropped

def _add_conflict_links(
    links: Sequence[Mapping[str, Any]],
    pages: Sequence[Mapping[str, Any]],
    *,
    client: str,
) -> tuple[list[dict[str, Any]], int]:
    """The typed links the added pages record, and refuse one whose other side is absent.

    A conflict page's value is the relation, not the prose: two pages that state different
    numbers are readable on their own, and without the edge a reader has to notice the
    contradiction themselves. The row is the same shape the export writes, so a second pass
    finds it and adds nothing; a target this document does not carry is refused, because a
    disagreement whose other side is gone is a dangling pointer rather than a relation.
    """

    recorded = added_pages(client)
    slugs = {str(page["slug"]) for page in pages}
    existing = {
        (str(link.get("source")), str(link.get("target")), str(link.get("anchor")))
        for link in links
    }
    written = list(links)
    count = 0
    for slug in sorted(recorded):
        for target in recorded[slug]["conflicts_with"]:
            if target not in slugs:
                raise BundleCurationError(
                    f"the recorded page {slug!r} records a conflict with {target!r}, which is "
                    "not a page in this bundle; a disagreement whose other side is absent is "
                    "not a relation a reader can check"
                )
            identity = (slug, target, CONFLICT_ANCHOR)
            if identity in existing:
                continue
            written.append(
                {
                    "source": slug,
                    "target": target,
                    "anchor": CONFLICT_ANCHOR,
                    "predicate": None,
                }
            )
            existing.add(identity)
            count += 1
    return written, count


def _move_claims(pages: list[dict[str, Any]], *, client: str) -> list[dict[str, str]]:
    """Move each recorded claim to the page it belongs to, and propose the page it joins.

    The claim is matched by its exact text — the text is what a reader can find — and it
    travels whole: its ``source_ref``, ``observed_at``, confidence and status are the record
    of who observed it, and rewriting any of them would be a new claim rather than a move. A
    claim already on its destination and gone from its source is the steady state, so a
    second pass does nothing. The page a claim lands on is recorded as ``proposed``: it now
    carries a claim nobody read there, and only a person accepts that.
    """

    by_slug = {str(page["slug"]): page for page in pages}
    moved: list[dict[str, str]] = []
    for rule in moved_claims(client):
        # The destination is never a source: a claim already on the page it belongs to is the
        # steady state a second pass sees, and taking it from itself would delete it.
        carriers = [
            by_slug[slug]
            for slug in rule["from"]
            if slug in by_slug and slug != rule["to"] and _carries(by_slug[slug], rule["text"])
        ]
        missing = [slug for slug in rule["from"] if slug not in by_slug]
        if missing:
            raise BundleCurationError(
                f"the recorded claim move leaves {missing[0]!r}, which is not a page in "
                "this bundle"
            )
        target = by_slug.get(rule["to"])
        if target is None:
            raise BundleCurationError(
                f"the recorded claim move joins {rule['to']!r}, which is not a page in this "
                "bundle"
            )
        leaving = [
            claim
            for claim in (carriers[0].get("claims") or () if carriers else ())
            if str(claim.get("text") or "") == rule["text"]
        ]
        arriving = [
            claim
            for claim in target.get("claims") or ()
            if str(claim.get("text") or "") == rule["text"]
        ]
        if len(carriers) > 1 or len(leaving) > 1 or len(arriving) > 1:
            where = carriers[0]["slug"] if carriers else rule["to"]
            raise BundleCurationError(
                f"the recorded claim move matches more than one claim on {where!r}; a copy "
                "is not a move, and a person decides which of them is the claim"
            )
        if not leaving:
            if arriving:
                continue
            raise BundleCurationError(
                f"the recorded claim move names a claim {rule['text'][:80]!r} that none of "
                f"{rule['from']!r} carries; a move whose claim nobody holds is a typo in the "
                "file, not a steady state"
            )
        carriers[0]["claims"] = [
            claim
            for claim in carriers[0].get("claims") or ()
            if str(claim.get("text") or "") != rule["text"]
        ]
        if not arriving:
            target["claims"] = [*(target.get("claims") or ()), dict(leaving[0])]
            target["status"] = "proposed"
        moved.append(dict(rule))
    return moved


def _carries(page: Mapping[str, Any], text: str) -> bool:
    """Whether a page carries a claim with exactly this text."""

    return any(str(claim.get("text") or "") == text for claim in page.get("claims") or ())


def _drop_removed_source_targets(
    pages: list[dict[str, Any]], *, gone: Set[str]
) -> list[dict[str, str]]:
    """Take the page pointer out of a source reference whose page this pass removed.

    ``source_refs`` is where a page says which document it read, and one entry can carry both
    ``path`` (the file) and ``target`` (a page in this bundle). When the target page goes for
    a recorded reason, the ``path`` is still true and the pointer is not — so the pointer goes
    and the path stays, and the page is recorded as ``proposed`` for the same reason the
    wikilink rewrite proposes one: a reviewer read that reference.

    This is derived from the drop rather than recorded per reference, deliberately: the
    target is gone for a reason already in the file, and a second table would repeat that
    reason once per reference and could still disagree with the drop.
    """

    removed: list[dict[str, str]] = []
    for page in pages:
        references = page.get("source_refs")
        if not references:
            continue
        kept: list[Any] = []
        changed = False
        for reference in references:
            target = reference.get("target") if isinstance(reference, Mapping) else None
            if target is not None and str(target) in gone:
                kept.append(
                    {key: value for key, value in dict(reference).items() if key != "target"}
                )
                changed = True
                removed.append({"page": str(page["slug"]), "target": str(target)})
                continue
            kept.append(reference)
        if not changed:
            continue
        page["source_refs"] = kept
        page["status"] = "proposed"
    return removed


def _write_out_serialised_bodies(pages: list[dict[str, Any]]) -> list[str]:
    """Turn a body the reader serialised into bullets; refuse to touch accepted text."""

    written: list[str] = []
    for page in pages:
        bullets = _bulleted(page.get("body", ""))
        if bullets is None or bullets == str(page.get("body")):
            continue
        if str(page.get("status") or "") == "accepted":
            raise BundleCurationError(
                f"page {page['slug']!r} is accepted and its body is a serialised section; "
                "the acceptance described the old text, so a person re-reads it before the "
                "curation rewrites it"
            )
        page["body"] = bullets
        written.append(str(page["slug"]))
    return written


def _rewrite_links(
    links: Sequence[Mapping[str, Any]],
    duplicates: Mapping[str, str],
    removed: Set[str],
) -> tuple[list[dict[str, Any]], int, int]:
    """Re-point a link through a dropped duplicate, then collapse rows that repeat.

    Dropping a page must not drop a real edge: a link that named a duplicate is re-pointed
    to the kept slug and kept unless the kept page already carries that exact row. A link
    with an endpoint that is gone for a reason other than duplication — a blank customer
    proof, an un-cataloged page, a recorded junk page — has nowhere to go; it is counted as
    dropped, not reported as a duplicate, so the provenance says which of the two happened.
    """

    rows: dict[tuple[str, str, str, Any], dict[str, Any]] = {}
    collapsed = 0
    dropped = 0
    for link in links:
        source = str(link["source"])
        target = str(link["target"])
        if source in removed or target in removed:
            dropped += 1
            continue
        row = (
            duplicates.get(source, source),
            duplicates.get(target, target),
            str(link["anchor"]),
            link["predicate"],
        )
        if row[0] == row[1]:
            raise BundleCurationError(
                f"link {source!r} -> {target!r} would point at itself once the duplicate was "
                "dropped; a person decides what that edge meant"
            )
        if row in rows:
            collapsed += 1
            continue
        rows[row] = {
            "source": row[0],
            "target": row[1],
            "anchor": row[2],
            "predicate": row[3],
        }
    return list(rows.values()), collapsed, dropped


def _curation_sentence(
    provenance: Mapping[str, Any],
    *,
    duplicates: Mapping[str, str],
    collapsed_links: int,
    dropped_links: int,
    blanks: Set[str],
    dropped: Mapping[str, Mapping[str, str]],
    uncataloged: Set[str],
    rewritten: Sequence[str],
    repaired: Sequence[str],
    retyped: Sequence[str],
    written_out: Sequence[str],
    replaced: Sequence[str],
    added: Sequence[str],
    conflict_links: int,
    moved: Sequence[Mapping[str, str]],
    retargeted: Sequence[Mapping[str, str]],
    supersessions: Mapping[str, Sequence[str]],
    source_pages_added: int = 0,
    source_pages_replaced: int = 0,
    source_pages_extended: int = 0,
    source_links_added: int = 0,
    source_links_dropped: int = 0,
) -> str:
    """The rules this module applies, then what this file's curation did, pass by pass."""

    rules = "; ".join(
        [
            DEDUPLICATION_RULE,
            BLANK_CUSTOMER_PROOF_RULE,
            DROP_TYPE_RULE,
            DROP_RECORDED_RULE,
            RETYPE_RULE,
            LIST_BODY_RULE,
            ADDED_PAGE_RULE,
            SOURCE_PAGE_RULE,
            ORPHANED_ANCHOR_RULE,

            CONFLICT_LINK_RULE,
            BODY_REPLACEMENT_RULE,
            MOVED_CLAIM_RULE,
            SOURCE_REF_POINTER_RULE,
            WIKILINK_REWRITE_RULE,
            "a page whose body the curation rewrites is recorded as proposed",
        ]
    )
    facts = {
        "duplicates": duplicates,
        "collapsed_links": collapsed_links,
        "dropped_links": dropped_links,
        "blanks": blanks,
        "dropped": dropped,
        "uncataloged": uncataloged,
        "rewritten": rewritten,
        "repaired": repaired,
        "retyped": retyped,
        "written_out": written_out,
        "replaced": replaced,
        "added": added,
        "conflict_links": conflict_links,
        "moved": moved,
        "retargeted": retargeted,
        "supersessions": supersessions,
        "source_pages_added": source_pages_added,
        "source_pages_replaced": source_pages_replaced,
        "source_pages_extended": source_pages_extended,
        "source_links_added": source_links_added,
        "source_links_dropped": source_links_dropped,
    }
    recorded = _recorded_facts(provenance)
    if recorded is None:
        return f"{rules}; {_RECORDED_FACTS}" + _run_facts(
            **facts, include_zeroes=True
        )
    changed = _run_facts(**facts, include_zeroes=False)
    return (
        f"{rules}; {_RECORDED_FACTS}{recorded}; then {changed}"
        if changed
        else f"{rules}; {_RECORDED_FACTS}{recorded}"
    )


def curate_document(
    document: Mapping[str, Any],
    *,
    client: str,
    positioning_body: str | None = None,
    pricing_body: str | None = None,
) -> dict[str, Any]:
    """The curated form of one bundle: junk out, misfilings righted, bodies readable.

    ``positioning_body`` and ``pricing_body`` are the corrected text for those two pages; a
    caller that passes neither gets the structural curation only. Every dropped row is
    accounted for — a page in ``provenance.dropped_pages`` with its reason, a link in the
    pass's counts, a wikilink in ``provenance.bodies_rewritten`` — and the digest is
    recomputed by :func:`~organization_knowledge.brain_bundle.digest_payload`, never typed
    by hand. ``legacy_page_types`` is derived from the pages that remain, so the declaration
    cannot outlive the pages it named.
    """

    pages = [dict(page) for page in document["pages"]]
    previous = dict(document.get("provenance") or {})
    recorded_drops = dict(previous.get("dropped_pages") or {})
    # How a body can name a page is read before anything is dropped, plus the pages an earlier
    # pass recorded as dropped: a wikilink resolves against the document a reader of the
    # export saw, so a target two pages share stays resolvable while either of them is kept.
    index = _page_index(pages, recorded=recorded_drops)
    carried = {str(page["slug"]) for page in pages}
    pages, duplicates = _drop_duplicates(pages)
    pages, blanks = _drop_blank_customer_proof(pages)
    # The retype runs before the drops: a recorded retype may move a page out of a type the
    # file names as junk, and a rule that decides what a page IS outranks one that removes a
    # type. A recorded retype that names a dropped page still wins, and the page is dropped
    # afterwards like any other.
    pages, retyped = _retype(pages, str(client))
    pages, dropped, uncataloged = _drop_pages(pages, client=str(client))
    # A slug an earlier pass dropped is gone; a page the document still carries is not, even
    # if an old record calls it dropped — a rule a person removed does not keep deleting.
    gone = (set(recorded_drops) - carried) | set(dropped)
    # A page this pass removed has nowhere for a LINK to point, but a duplicate's twin is
    # different: the edge is re-pointed at the slug that was kept, so the links see only the
    # pages nothing can point at. A BODY that named the twin keeps its words and loses the
    # pointer, so the wikilink rewrite sees all three rules' removals.
    link_removed = set(blanks) | gone
    removed = link_removed | set(duplicates)
    kept_links, collapsed_links, dropped_links = _rewrite_links(
        document["links"], duplicates, link_removed
    )
    # A source reference can point at a page as well as at a file: a pointer at a page this
    # pass removed keeps its path and loses the pointer, so no kept page cites a page the
    # bundle no longer carries.
    retargeted = _drop_removed_source_targets(pages, gone=gone)

    # Before the body rewrites on purpose: this rule refuses an accepted page, and it has to
    # read the status the file arrived with, not one a later pass just set.
    written_out = _write_out_serialised_bodies(pages)

    repaired: list[str] = []
    repairs = {
        "positioning": positioning_body,
        f"pricing-{client}": pricing_body,
    }
    for page in pages:
        replacement = repairs.get(str(page["slug"]))
        if replacement is None:
            continue
        # Compared against the plain-text form the rewrite below will produce, so a repair
        # whose only difference is a dead wikilink is not re-applied on every pass.
        if str(page.get("body")) == _plain_dropped_wikilinks(
            replacement, index=index, dropped=removed
        ):
            continue
        page["body"] = replacement
        # The snapshot's review state described the old text; a changed body is a proposal.
        page["status"] = "proposed"
        repaired.append(str(page["slug"]))

    bodies_before = {str(page["slug"]): str(page.get("body") or "") for page in pages}
    replaced = _replace_bodies(pages, client=str(client), index=index, removed=removed)
    # What the replaced bodies used to say, so a link anchored on a sentence the replacement
    # removed can go with it. `_replace_bodies` returns slugs only, and the source-page rule
    # needs the text it replaced to tell a live anchor from an orphaned one.
    replaced_before = {
        str(page["slug"]): bodies_before[str(page["slug"])]
        for page in pages
        if str(page["slug"]) in bodies_before
        and bodies_before[str(page["slug"])] != str(page.get("body") or "")
    }

    rewritten = _rewrite_dangling_wikilinks(pages, index=index, dropped=removed)

    # After the rewrites on purpose: a recorded page is written exactly as the file records it,
    # so a second pass finds it byte-identical and a wikilink in it that names a page this
    # bundle does not carry is a lint finding against the fixture rather than a silent edit.
    pages, added = _add_pages(pages, client=str(client), gone=gone)
    # After the recorded pages, so a reader page can replace one this file adds, and before the
    # claims, so a moved claim lands on the page a reader wrote.
    pages, kept_links, source_facts = _source_pages(
        pages,
        kept_links,
        client=str(client),
        index=index,
        removed=removed,
        replaced_before=replaced_before,
    )
    source_pages_added = source_facts["pages_added"]
    source_pages_replaced = source_facts["pages_replaced"]
    source_pages_extended = source_facts["pages_extended"]
    source_links_added = source_facts["links_added"]
    source_links_dropped = source_facts["links_dropped"]
    moved = _move_claims(pages, client=str(client))
    kept_links, conflict_links = _add_conflict_links(kept_links, pages, client=str(client))

    provenance = {
        key: value
        for key, value in previous.items()
        if key
        not in {
            "digest",
            "page_count",
            "link_count",
            "page_status",
            "curated_by",
            "curated_at",
            "curation",
        }
    }
    provenance.update(
        page_count=len(pages),
        link_count=len(kept_links),
        page_status=dict(sorted(Counter(str(page["status"]) for page in pages).items())),
        # The file's own record of what is absent, carried forward so a later pass cannot
        # forget it; a mapping is written out in slug order by the canonical form.
        dropped_pages={**dict(previous.get("dropped_pages") or {}), **dropped},
        # What each added page replaces, carried forward like the drop record. The bundle
        # format refuses a page-level ``supersedes``, so this is where the relation lives
        # until a person applies it.
        supersessions={
            **dict(previous.get("supersessions") or {}),
            **{
                slug: spec["supersedes"]
                for slug, spec in added_pages(str(client)).items()
                if spec["supersedes"]
            },
        },
        bodies_rewritten=sorted({*(previous.get("bodies_rewritten") or ()), *rewritten}),
        curated_by=CURATED_BY,
        curated_at=previous.get("curated_at") or datetime.now(timezone.utc).isoformat(),
        curation=_curation_sentence(
            previous,
            duplicates=duplicates,
            collapsed_links=collapsed_links,
            dropped_links=dropped_links,
            blanks=blanks,
            dropped=dropped,
            uncataloged=uncataloged,
            rewritten=rewritten,
            repaired=repaired,
            retyped=retyped,
            written_out=written_out,
            replaced=replaced,
            added=added,
            conflict_links=conflict_links,
            moved=moved,
            retargeted=retargeted,
            # What *this* pass recorded, so a pass that added nothing records nothing and the
            # sentence stays a fixed point; the provenance mapping below is carried forward.
            supersessions={
                slug: spec["supersedes"]
                for slug, spec in added_pages(str(client)).items()
                if spec["supersedes"] and slug in added
            },
            source_pages_added=source_pages_added,
            source_pages_replaced=source_pages_replaced,
            source_pages_extended=source_pages_extended,
            source_links_added=source_links_added,
            source_links_dropped=source_links_dropped,
        ),
    )
    # The declaration is derived from the data, as the exporter derives it, so a file that no
    # longer carries a legacy page no longer declares one; a file that still does still can.
    legacy = sorted(
        {
            str(page["page_type"])
            for page in pages
            if str(page["page_type"]) not in PAGE_CATALOG
        }
    )
    result = brain_bundle.bundle_document(
        client=str(document["client"]),
        legacy_page_types=legacy,
        pages=pages,
        links=kept_links,
        provenance=provenance,
    )
    if result != document:
        result["provenance"]["curated_at"] = datetime.now(timezone.utc).isoformat()
    return result
