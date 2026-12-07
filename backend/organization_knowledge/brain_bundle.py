"""The frozen product-path Brain bundle: one data file, one digest, one loader.

WHAT THE BUNDLE IS
------------------
``migration/fixtures/<client>/brain_bundle.yaml`` is the output of the product-path
Brain migration (``organization_knowledge.migration``) frozen as data: every page the
migration produced, its claims, and the links between them. It exists so the same Brain
can be reproduced in any organization from the application image alone, and so a
regeneration can be diffed rather than eyeballed.

The bundle is written by :func:`export_bundle_document` (command
``export_brain_bundle``). A migration re-run, a corrected gap page or a new transcript shows
up as a bundle diff.

The one recorded exception is curation of what the migration got wrong:
:mod:`organization_knowledge.migration.bundle_curation` removes exact duplicate pages,
drops blank contact scrapes filed as proof, drops the pages that are not knowledge (page
types outside the catalog, which the client's own fixture names, and the pages it names by
slug), replaces two bodies whose extraction was wrong, rewrites a ``[[wikilink]]`` whose
target it removed to that link's own text, and records two classes the export reproduces
faithfully — page types the reader took from where it found the text rather than from what
the text is, and section bodies it serialised as Python containers instead of writing out.
``provenance.curated_by`` / ``curated_at`` / ``curation`` record the pass, and
``provenance.dropped_pages`` (slug -> title, type and reason) and
``provenance.bodies_rewritten`` keep what it removed and what it rewrote. A re-export of the
same source reproduces the uncurated file and
drops that provenance, so the curation must be re-applied; the bundle-lint test in
``tests/test_brain_bundle.py`` fails until it is.

LOADING IS PROPOSING. ACCEPTANCE IS A PERSON'S ACT.
---------------------------------------------------
Every write this module makes is a **proposal**: pages and claims go through
:func:`organization_knowledge.brain_review.propose_page`, links through
:func:`organization_knowledge.brain_links.write_typed_link` (or an untyped
:class:`~organization_knowledge.models.BrainLink` row when the bundle carries no
predicate). Nothing here accepts, dismisses or restores anything:
``brain_review.accept`` refuses every non-person actor by design, and the OKF page lane
states the same rule. A load therefore ends with *N proposals awaiting acceptance by an
organization administrator*, and ``review_state`` in the bundle is provenance that is
never replayed.

THE DIGEST IS A FUNCTION OF DATA ONLY
-------------------------------------
Review state is not data: every ``status`` field, and a page's original ``author``,
are stripped before hashing. Everything else is ordered totally — pages by slug, claims
by ``(observed_at, text, source_ref, confidence)``, links by
``(source, target, anchor, predicate)``, roles by
``(valid_from, role, source_ref, valid_to)`` — so a bundle exported from any cell, in any
row order, hashes to the same value. Row ids are never digested: they differ per
organization, and identity here is the slug.

WHAT THE EXPORTER REFUSES, AND WHY
----------------------------------
The bundle cannot represent ``BrainPage.business_metadata`` (the typed curated-page
schema), a source-backed copy (``source_projection_id``), or a link's
``predicate_label`` / ``as_of`` / ``valid_to`` / ``confidence``. A retired page
(``status="open"``) is not refused but **excluded and counted**: refusing it made the
export impossible for any organization that had ever retired a page, and a bundle that
cannot be exported cannot be regenerated. ``provenance.pages_excluded`` and
``provenance.links_to_excluded_pages`` record what left and why. Rather than drop them silently and call the digest losslessness, the
exporter raises :class:`BrainBundleUnrepresentable` and names the field, the count and
one example. The digest is therefore a proof of losslessness *over the fields the bundle
represents*, and nothing more.

WHY A LANE BESIDE ``okf/brain_ingest.py``
-----------------------------------------
``okf-brain-pages.v1`` is the interchange lane for an external drop: arbitrary document
set, per-item receipts, ``v2_status`` publisher assertions, disposition accounting. This
lane has one input — the exporter's own canonical file — and one purpose: prove that the
product-path output reproduces, byte for byte, in another organization. It reuses the
same vocabulary (``new`` / ``identical`` / ``conflicting``, an unchanged second apply),
the same proposal service, and the same link writer. A change that needs to admit an
arbitrary bundle belongs in the OKF lane, not here.

WHAT THE LOADER WRITES, FIELD BY FIELD
--------------------------------------
``propose_page`` owns page type, title, slug, body, ``as_of``, folder and claims. The
remaining page state is written by this module in the same transaction, because the
proposal service does not take it and because some of it must obey the product's own
derivation:

* ``page_group`` must equal ``PAGE_GROUPS[page_type]`` for a catalog type (the product
  derives it; data may not disagree). A declared legacy type keeps the group the snapshot
  recorded, because its rows predate the derivation and the snapshot carries both
  ``outcome/log`` and ``outcome/evergreen``;
* ``visibility`` must be ``"org"`` — the only value any Brain read honours today, so a
  bundle cannot promise a restriction the product does not enforce;
* ``supersedes`` must be empty — the typed curated-page schema owns supersession;
* ``review_ttl`` (1..3650) and ``last_verified`` (a real date, not in the future) are
  bounded rather than trusted;
* ``roles`` are validated by :func:`~organization_knowledge.brain_ontology.normalize_roles`
  and written with ``status="proposed"`` for every entry, so no loaded role serves a read;
  an administrator re-enters an accepted role after the page is accepted, because
  ``brain_roles.set_page_role`` requires an accepted page and replaces the proposal.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import yaml
from django.db import transaction

from tenancy.connection_manager import current_tenant_db_alias

from . import brain_review
from ._wiki_catalog_queries import scoped
from .brain_ontology import OntologyError, normalize_roles, resolve_predicate
from .business_pages import PAGE_CATALOG
from .migration.client_data import ClientFixtureError, fixture_root, load_client_fixture
from .models import (
    BRAIN_PAGE_TYPE_KEYS,
    CONFIDENCE_LEVELS,
    PAGE_GROUPS,
    VISIBILITY_LEVELS,
    BrainClaim,
    BrainLink,
    BrainPage,
)
from .services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeRequestContext,
    _bind_database_scope,
    _validate_context,
)

BUNDLE_SCHEMA = "brain-bundle@1"
BUNDLE_FIXTURE_NAME = "brain_bundle"
BUNDLE_CLIENT_NAMESPACE = "brain-bundle"
#: Longest body a bundle may carry. The product path bounds a page at 50 000 characters;
#: the ceiling here is the bound that keeps one fixture from becoming a memory problem.
MAX_BODY_CHARS = 100_000
MAX_REVIEW_TTL_DAYS = 3650
#: The review queue answers at most ``brain_review.MAX_QUEUE_ROWS`` rows per call and has no
#: offset or cursor, so a larger load drains as decisions remove rows — not in pages, and the
#: runbook says so in those words.
REVIEW_QUEUE_NEXT_STEP = (
    "{count} proposals will await acceptance by an organization admin in "
    "Manage > Review > Review Brain proposals."
)

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,199}$")
_CLIENT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_TOP_LEVEL_KEYS = frozenset({"schema", "client", "provenance", "legacy_page_types", "pages", "links"})
_PAGE_KEYS = frozenset(
    {
        "slug",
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
        "claims",
        "status",
        "author",
    }
)
_CLAIM_KEYS = frozenset({"text", "source_ref", "observed_at", "confidence", "status"})
_LINK_KEYS = frozenset({"source", "target", "anchor", "predicate"})
#: Review state, stripped from the digest and never replayed on load.
_PAGE_PROVENANCE_KEYS = frozenset({"status", "author"})
_CLAIM_PROVENANCE_KEYS = frozenset({"status"})
_ROLE_PROVENANCE_KEYS = frozenset({"status"})
_DECIDED_AWAY_LINK_STATUSES = frozenset({"retracted", "superseded"})
_PAGE_STATUSES = frozenset(BrainPage.Status.values)
_CLAIM_STATUSES = frozenset({BrainClaim.Status.ACCEPTED, BrainClaim.Status.PROPOSED})

#: Dispositions a bundle row can have against one organization.
STATE_NEW = "new"
STATE_IDENTICAL = "identical"
STATE_CONFLICTING = "conflicting"


def catalog_group(page_type: str) -> str:
    """The six-group catalog group of a page type, or ``legacy`` outside the catalog."""

    entry = PAGE_CATALOG.get(page_type)
    return entry[0].lower() if entry else "legacy"


class BrainBundleError(Exception):
    """A bundle cannot be read, validated, diffed or written. ``code`` is stable."""

    code = "brain_bundle_error"


class BrainBundleInvalid(BrainBundleError):
    """The bundle file is not a valid ``brain-bundle@1`` document."""

    code = "brain_bundle_invalid"


class BrainBundleUnrepresentable(BrainBundleError):
    """An organization holds state the bundle cannot represent. Nothing is written."""

    code = "brain_bundle_unrepresentable"


class BrainBundleConflict(BrainBundleError):
    """At least one slug already exists with different content. Nothing is written."""

    code = "brain_bundle_conflict"


class BrainBundleHashMismatch(BrainBundleError):
    """The reviewed ``diff_hash`` no longer matches the organization's current state."""

    code = "brain_bundle_hash_mismatch"


def _refuse(message: str, *, code: str = BrainBundleInvalid.code) -> BrainBundleError:
    error = BrainBundleInvalid(message)
    error.code = code
    return error


# ---------------------------------------------------------------------------
# reading and validating the file
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BundleClaim:
    text: str
    source_ref: str
    observed_at: str
    confidence: str
    status: str


@dataclass(frozen=True)
class BundlePage:
    slug: str
    page_type: str
    title: str
    body: str
    as_of: str
    folder: str
    page_group: str
    confidence: str
    visibility: str
    review_ttl: int | None
    last_verified: str | None
    supersedes: str
    source_refs: tuple[Any, ...] | None
    roles: tuple[dict[str, Any], ...] | None
    facets: Mapping[str, Any] | None
    claims: tuple[BundleClaim, ...]
    status: str
    author: Mapping[str, str]

    def claims_payload(self) -> list[dict[str, Any]]:
        """The claims in the shape ``brain_review.propose_page`` accepts."""

        return [
            {
                "text": claim.text,
                "source_ref": claim.source_ref,
                "observed_at": claim.observed_at,
                "confidence": claim.confidence,
            }
            for claim in self.claims
        ]

    def proposal_roles(self) -> list[dict[str, Any]] | None:
        """The recorded roles with every status forced to ``proposed``.

        A load proposes; it never grants a role. The person who accepts the page
        re-enters the role through ``brain_roles.set_page_role``.
        """

        if self.roles is None:
            return None
        return [
            {**dict(entry), "status": "proposed"}
            for entry in self.roles
        ]


@dataclass(frozen=True)
class BundleLink:
    source: str
    target: str
    anchor: str
    predicate: str | None


@dataclass(frozen=True)
class BrainBundle:
    client: str
    legacy_page_types: tuple[str, ...]
    pages: tuple[BundlePage, ...]
    links: tuple[BundleLink, ...]
    provenance: Mapping[str, Any]
    digest: str

    @property
    def by_slug(self) -> dict[str, BundlePage]:
        return {page.slug: page for page in self.pages}

    @property
    def counts_by_type(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for page in self.pages:
            counts[page.page_type] = counts.get(page.page_type, 0) + 1
        return dict(sorted(counts.items()))

    @property
    def counts_by_group(self) -> dict[str, int]:
        """Counts in the six catalog groups, with a ``legacy`` bucket for pre-catalog types.

        ``page_group`` on a page is the *behaviour* (evergreen / learned / log); this is
        the catalog's six-group reading of the same pages. The two are different questions
        and the runbook says so.
        """

        counts: dict[str, int] = {}
        for page in self.pages:
            group = catalog_group(page.page_type)
            counts[group] = counts.get(group, 0) + 1
        return dict(sorted(counts.items()))

    @property
    def counts_by_status(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for page in self.pages:
            counts[page.status] = counts.get(page.status, 0) + 1
        return dict(sorted(counts.items()))

    @property
    def actor_ref(self) -> str:
        """The acting identity every row this bundle writes carries."""

        return f"{BUNDLE_CLIENT_NAMESPACE}:{self.client}:{self.digest.split(':', 1)[-1][:12]}"


def require_client_slug(client: str) -> str:
    """The one client-slug rule, applied before the value is a path or an identity."""

    text = str(client or "").strip()
    if not _CLIENT.fullmatch(text):
        raise _refuse(
            f"client {client!r} is not a client slug: lowercase letters, digits, '_' and "
            "'-', at most 64 characters"
        )
    return text


def fixture_path(client: str) -> Path:
    """Where the canonical bundle for ``client`` lives, or would live."""

    return fixture_root() / require_client_slug(client) / f"{BUNDLE_FIXTURE_NAME}.yaml"


def load_bundle(client: str, *, path: str | Path | None = None) -> BrainBundle:
    """Read and validate the bundle for one client.

    ``path`` exists for tests and for a regeneration diff; the default is the packaged
    fixture, so an operator never points the loader at an arbitrary file by accident.
    """

    client = require_client_slug(client)
    if path is not None:
        candidate = Path(path)
        if not candidate.is_file():
            raise _refuse(f"bundle not found: {candidate}")
        try:
            document = yaml.safe_load(candidate.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise _refuse(f"{candidate.name} is not valid YAML: {exc}") from exc
        bundle = parse_bundle(document, label=str(candidate))
        if bundle.client != client:
            raise _refuse(
                f"{candidate} names client {bundle.client!r} but the loader was given "
                f"{client!r}; a bundle is loaded for the client it belongs to"
            )
        return bundle
    try:
        document = load_client_fixture(client, BUNDLE_FIXTURE_NAME)
    except ClientFixtureError as exc:
        raise _refuse(str(exc)) from exc
    if document is None:
        raise _refuse(f"no {BUNDLE_FIXTURE_NAME}.yaml fixture exists for client {client!r}")
    bundle = parse_bundle(document, label=str(fixture_path(client)))
    if bundle.client != client:
        raise _refuse(
            f"{fixture_path(client)} names client {bundle.client!r}, not {client!r}"
        )
    return bundle


def parse_bundle(document: Any, *, label: str = "bundle") -> BrainBundle:
    """Validate one ``brain-bundle@1`` mapping and return it typed."""

    if not isinstance(document, Mapping):
        raise _refuse(f"{label} must be a YAML mapping")
    keys = frozenset(document)
    unknown, missing = keys - _TOP_LEVEL_KEYS, _TOP_LEVEL_KEYS - keys - {"provenance"}
    if unknown or missing:
        raise _refuse(
            f"{label} has the wrong top-level keys: unknown={sorted(unknown)} missing={sorted(missing)}"
        )
    if document["schema"] != BUNDLE_SCHEMA:
        raise _refuse(f"{label} declares schema {document['schema']!r}; expected {BUNDLE_SCHEMA!r}")
    client = str(document["client"] or "").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", client):
        raise _refuse(f"{label} names client {client!r}, which is not a client slug")
    legacy = document["legacy_page_types"]
    if not isinstance(legacy, Sequence) or isinstance(legacy, (str, bytes)):
        raise _refuse(f"{label} legacy_page_types must be a list")
    legacy_types = tuple(sorted({str(value) for value in legacy}))
    outside_model = sorted(set(legacy_types) - set(BRAIN_PAGE_TYPE_KEYS))
    if outside_model:
        raise _refuse(
            f"{label} declares legacy page types the model does not allow: {outside_model}"
        )
    pages = _parse_pages(document["pages"], legacy=set(legacy_types), label=label)
    links = _parse_links(document["links"], slugs={page.slug for page in pages}, label=label)
    digest = digest_payload(document)
    provenance = document.get("provenance") or {}
    if provenance and provenance.get("digest") and provenance["digest"] != digest:
        raise _refuse(
            f"{label} provenance records digest {provenance['digest']!r} but the data hashes "
            f"to {digest!r}: the file was edited after it was written"
        )
    return BrainBundle(
        client=client,
        legacy_page_types=legacy_types,
        pages=tuple(sorted(pages, key=lambda page: page.slug)),
        links=tuple(sorted(links, key=_link_sort_key)),
        provenance=provenance,
        digest=digest,
    )


def _parse_pages(raw: Any, *, legacy: set[str], label: str) -> list[BundlePage]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise _refuse(f"{label} pages must be a list")
    pages: list[BundlePage] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        where = f"{label} page {index}"
        if not isinstance(entry, Mapping):
            raise _refuse(f"{where} must be an object")
        keys = frozenset(entry)
        if keys != _PAGE_KEYS:
            raise _refuse(
                f"{where} has the wrong keys: unknown={sorted(keys - _PAGE_KEYS)} "
                f"missing={sorted(_PAGE_KEYS - keys)}"
            )
        slug = str(entry["slug"] or "").strip()
        if not _SLUG.fullmatch(slug):
            raise _refuse(f"{where} slug {slug!r} is not lowercase letters, digits and hyphens")
        if slug in seen:
            raise _refuse(f"{where} repeats slug {slug!r}; a bundle names each page once")
        seen.add(slug)
        page_type = str(entry["page_type"] or "").strip()
        if page_type not in BRAIN_PAGE_TYPE_KEYS:
            raise _refuse(f"{where} page_type {page_type!r} is not a Brain page type")
        if page_type not in PAGE_CATALOG and page_type not in legacy:
            raise _refuse(
                f"{where} page_type {page_type!r} is outside the page catalog and is not a "
                "declared legacy type"
            )
        title = str(entry["title"] or "").strip()
        if not title or len(title) > 255:
            raise _refuse(f"{where} title must be 1 to 255 characters")
        body = entry["body"]
        if not isinstance(body, str) or len(body) > MAX_BODY_CHARS:
            raise _refuse(f"{where} body must be text of at most {MAX_BODY_CHARS} characters")
        folder = str(entry["folder"] or "").strip()
        if folder and not _SLUG.fullmatch(folder):
            raise _refuse(f"{where} folder {folder!r} is not lowercase letters, digits and hyphens")
        page_group = str(entry["page_group"] or "").strip()
        if page_group not in PAGE_GROUPS.values():
            raise _refuse(f"{where} page_group {page_group!r} is not a Brain page group")
        if page_type in PAGE_CATALOG and page_group != PAGE_GROUPS.get(page_type):
            raise _refuse(
                f"{where} page_group {page_group!r} disagrees with the product's own group "
                f"{PAGE_GROUPS.get(page_type)!r} for {page_type!r}; for a catalog type the group "
                "is derived, not data"
            )
        confidence = str(entry["confidence"] or "").strip()
        if confidence and confidence not in CONFIDENCE_LEVELS:
            raise _refuse(f"{where} confidence {confidence!r} is not a confidence level")
        visibility = str(entry["visibility"] or "").strip()
        if visibility not in VISIBILITY_LEVELS:
            raise _refuse(f"{where} visibility {visibility!r} is not a visibility level")
        if visibility != "org":
            raise _refuse(
                f"{where} visibility {visibility!r} is refused: only 'org' is enforced by a "
                "Brain read, so a bundle cannot promise a restriction the product does not keep"
            )
        review_ttl = entry["review_ttl"]
        if review_ttl is not None:
            if not isinstance(review_ttl, int) or isinstance(review_ttl, bool):
                raise _refuse(f"{where} review_ttl must be a whole number of days or null")
            if not 1 <= review_ttl <= MAX_REVIEW_TTL_DAYS:
                raise _refuse(f"{where} review_ttl must be between 1 and {MAX_REVIEW_TTL_DAYS} days")
        last_verified = entry["last_verified"]
        if last_verified is not None:
            if not isinstance(last_verified, str):
                raise _refuse(f"{where} last_verified must be an ISO date or null")
            try:
                verified_on = date.fromisoformat(last_verified)
            except ValueError as exc:
                raise _refuse(f"{where} last_verified {last_verified!r} is not an ISO date") from exc
            if verified_on > datetime.now(timezone.utc).date():
                raise _refuse(f"{where} last_verified {last_verified!r} is in the future")
        supersedes = str(entry["supersedes"] or "").strip()
        if supersedes:
            raise _refuse(
                f"{where} supersedes is refused: the typed curated-page schema owns "
                "supersession, and a bundle cannot assert it"
            )
        source_refs = entry["source_refs"]
        if source_refs is not None:
            if not isinstance(source_refs, Sequence) or isinstance(source_refs, (str, bytes)):
                raise _refuse(f"{where} source_refs must be a list of objects or null")
            for ref in source_refs:
                if not isinstance(ref, Mapping):
                    raise _refuse(f"{where} source_refs entries must be objects")
        facets = entry["facets"]
        if facets is not None and not isinstance(facets, Mapping):
            raise _refuse(f"{where} facets must be an object or null")
        try:
            roles = normalize_roles(entry["roles"])
        except OntologyError as exc:
            raise _refuse(f"{where} roles are not valid: {exc}") from exc
        status = str(entry["status"] or "").strip()
        if status not in _PAGE_STATUSES:
            raise _refuse(f"{where} status {status!r} is not a Brain page status")
        if status == BrainPage.Status.OPEN:
            raise _refuse(
                f"{where} is retired (status 'open'); a retired page is not bundle data and a "
                "bundle cannot re-admit it"
            )
        author = entry["author"]
        if not isinstance(author, Mapping) or set(author) != {"kind", "ref"}:
            raise _refuse(f"{where} author must be {{kind, ref}}")
        if author["kind"] not in BrainPage.AuthorKind.values:
            raise _refuse(f"{where} author.kind {author['kind']!r} is not an author kind")
        pages.append(
            BundlePage(
                slug=slug,
                page_type=page_type,
                title=title,
                body=body,
                as_of=_aware_iso(entry["as_of"], where=f"{where} as_of"),
                folder=folder,
                page_group=page_group,
                confidence=confidence,
                visibility=visibility,
                review_ttl=review_ttl,
                last_verified=last_verified,
                supersedes=supersedes,
                source_refs=tuple(source_refs) if source_refs is not None else None,
                roles=tuple(roles) if roles is not None else None,
                facets=dict(facets) if facets is not None else None,
                claims=_parse_claims(entry["claims"], where=where),
                status=status,
                author={"kind": str(author["kind"]), "ref": str(author["ref"] or "")},
            )
        )
    return pages


def _parse_claims(raw: Any, *, where: str) -> tuple[BundleClaim, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise _refuse(f"{where} claims must be a list")
    claims: list[BundleClaim] = []
    for index, entry in enumerate(raw):
        claim_where = f"{where} claim {index}"
        if not isinstance(entry, Mapping):
            raise _refuse(f"{claim_where} must be an object")
        keys = frozenset(entry)
        if keys != _CLAIM_KEYS:
            raise _refuse(
                f"{claim_where} has the wrong keys: unknown={sorted(keys - _CLAIM_KEYS)} "
                f"missing={sorted(_CLAIM_KEYS - keys)}"
            )
        text = str(entry["text"] or "").strip()
        if not text:
            raise _refuse(f"{claim_where} text must contain a non-whitespace value")
        source_ref = str(entry["source_ref"] or "").strip()
        if not source_ref or len(source_ref) > 512:
            raise _refuse(f"{claim_where} source_ref must be 1 to 512 characters")
        confidence = str(entry["confidence"] or "").strip()
        if confidence not in BrainClaim.Confidence.values:
            raise _refuse(f"{claim_where} confidence {confidence!r} is not a claim confidence")
        status = str(entry["status"] or "").strip()
        if status not in _CLAIM_STATUSES:
            raise _refuse(f"{claim_where} status {status!r} is not a claim status")
        claims.append(
            BundleClaim(
                text=text,
                source_ref=source_ref,
                observed_at=_aware_iso(entry["observed_at"], where=f"{claim_where} observed_at"),
                confidence=confidence,
                status=status,
            )
        )
    return tuple(claims)


def _parse_links(raw: Any, *, slugs: set[str], label: str) -> list[BundleLink]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise _refuse(f"{label} links must be a list")
    links: list[BundleLink] = []
    for index, entry in enumerate(raw):
        where = f"{label} link {index}"
        if not isinstance(entry, Mapping):
            raise _refuse(f"{where} must be an object")
        keys = frozenset(entry)
        if keys != _LINK_KEYS:
            raise _refuse(
                f"{where} has the wrong keys: unknown={sorted(keys - _LINK_KEYS)} "
                f"missing={sorted(_LINK_KEYS - keys)}"
            )
        source = str(entry["source"] or "").strip()
        target = str(entry["target"] or "").strip()
        for endpoint in (source, target):
            if endpoint not in slugs:
                raise _refuse(f"{where} endpoint {endpoint!r} is not a page in this bundle")
        if source == target:
            raise _refuse(f"{where} links {source!r} to itself")
        anchor = str(entry["anchor"] or "").strip()
        if not anchor or len(anchor) > 255:
            raise _refuse(f"{where} anchor must be 1 to 255 characters")
        predicate = entry["predicate"]
        if predicate is not None:
            predicate = str(predicate).strip()
            try:
                resolve_predicate(predicate, None)
            except OntologyError as exc:
                raise _refuse(f"{where} predicate is not a core predicate: {exc}") from exc
        links.append(BundleLink(source=source, target=target, anchor=anchor, predicate=predicate))
    return links


def _aware_iso(value: Any, *, where: str) -> str:
    """One timestamp as a UTC ISO string, refusing a value without a timezone."""

    if not isinstance(value, str) or not value.strip():
        raise _refuse(f"{where} must be an ISO timestamp")
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise _refuse(f"{where} {value!r} is not an ISO timestamp") from exc
    if moment.tzinfo is None:
        raise _refuse(f"{where} {value!r} has no timezone")
    return moment.astimezone(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# canonical form and digest
# ---------------------------------------------------------------------------


def canonical_yaml(document: Any) -> str:
    """The one textual form of a bundle (or of any payload) used for writing and hashing."""

    return yaml.safe_dump(
        document,
        sort_keys=True,
        allow_unicode=True,
        default_flow_style=False,
        width=1_000_000,
    )


def _link_sort_key(link: BundleLink | Mapping[str, Any]) -> tuple[str, str, str, str]:
    if isinstance(link, Mapping):
        return (
            str(link.get("source")),
            str(link.get("target")),
            str(link.get("anchor")),
            str(link.get("predicate") or ""),
        )
    return (link.source, link.target, link.anchor, link.predicate or "")


def _role_sort_key(entry: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(entry.get("valid_from") or ""),
        str(entry.get("role") or ""),
        str(entry.get("source_ref") or ""),
        str(entry.get("valid_to") or ""),
    )


def _claim_sort_key(claim: BundleClaim | Mapping[str, Any]) -> tuple[str, str, str, str]:
    observed_at = claim["observed_at"] if isinstance(claim, Mapping) else claim.observed_at
    text = claim["text"] if isinstance(claim, Mapping) else claim.text
    source_ref = claim["source_ref"] if isinstance(claim, Mapping) else claim.source_ref
    confidence = claim["confidence"] if isinstance(claim, Mapping) else claim.confidence
    return (str(observed_at), str(text), str(source_ref), str(confidence))


def _strip(mapping: Mapping[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    return {key: value for key, value in mapping.items() if key not in keys}


def digest_view(document: Any) -> dict[str, Any]:
    """The payload with review state removed and every list in a total order."""

    # ``legacy_page_types`` is a declaration, not data: it names which pre-catalog page
    # types the file is allowed to carry. An export of a subset organization derives a
    # subset declaration, so it is excluded from the digest and validated separately.
    return {
        "schema": document["schema"],
        "client": document["client"],
        "pages": [
            {
                **_strip(page, _PAGE_PROVENANCE_KEYS),
                "claims": [
                    _strip(claim, _CLAIM_PROVENANCE_KEYS)
                    for claim in sorted(page["claims"], key=_claim_sort_key)
                ],
                "roles": (
                    None
                    if page["roles"] is None
                    else [
                        _strip(entry, _ROLE_PROVENANCE_KEYS)
                        for entry in sorted(page["roles"], key=_role_sort_key)
                    ]
                ),
            }
            for page in sorted(document["pages"], key=lambda page: str(page["slug"]))
        ],
        "links": [
            _strip(link, ())
            for link in sorted(document["links"], key=_link_sort_key)
        ],
    }


def digest_payload(document: Any) -> str:
    """``sha256:…`` over the canonical data of one bundle payload."""

    text = canonical_yaml(digest_view(document))
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def bundle_document(
    *,
    client: str,
    legacy_page_types: Sequence[str],
    pages: Sequence[Mapping[str, Any]],
    links: Sequence[Mapping[str, Any]],
    provenance: Mapping[str, Any],
) -> dict[str, Any]:
    """One canonical bundle file, digest included. Pages and links must already be data."""

    payload = {
        "schema": BUNDLE_SCHEMA,
        "client": client,
        "legacy_page_types": sorted({str(value) for value in legacy_page_types}),
        "pages": list(pages),
        "links": list(links),
    }
    digest = digest_payload(payload)
    return {
        **payload,
        "provenance": {**dict(provenance), "digest": digest},
    }


# ---------------------------------------------------------------------------
# the organization's current state, and the plan
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlanItem:
    slug: str
    page_type: str
    state: str
    status: str = ""
    reason: str = ""


@dataclass(frozen=True)
class BundlePlan:
    """What one load would do, and the hash a reviewer must pass back to do it."""

    client: str
    digest: str
    actor_ref: str
    items: tuple[PlanItem, ...]
    links_missing: int
    links_present: int
    link_conflicts: tuple[str, ...]
    diff_hash: str
    counts_by_type: Mapping[str, int]
    counts_by_group: Mapping[str, int]

    @property
    def counts(self) -> dict[str, int]:
        counts = {STATE_NEW: 0, STATE_IDENTICAL: 0, STATE_CONFLICTING: 0}
        for item in self.items:
            counts[item.state] += 1
        return counts

    @property
    def conflicts(self) -> tuple[PlanItem, ...]:
        return tuple(item for item in self.items if item.state == STATE_CONFLICTING)

    @property
    def next_step_line(self) -> str:
        return REVIEW_QUEUE_NEXT_STEP.format(count=self.counts[STATE_NEW])


def _system_context(
    organization: Any,
    *,
    actor_id: str,
    purpose: str,
    request_id: str,
    write: bool,
) -> KnowledgeRequestContext:
    return KnowledgeRequestContext.from_system_principal(
        organization=organization,
        actor_id=actor_id,
        permission_scope=(READ_PERMISSION, WRITE_PERMISSION) if write else (READ_PERMISSION,),
        purpose=purpose,
        request_id=request_id,
        system_actor_reason="the frozen Brain bundle loader reads, diffs and proposes pages",
    )


def plan_bundle(bundle: BrainBundle, *, organization: Any) -> BundlePlan:
    """Compare the bundle with one organization's current Brain. Writes nothing."""

    context = _system_context(
        organization,
        actor_id=f"system:{BUNDLE_CLIENT_NAMESPACE}:{bundle.client}",
        purpose="brain-bundle-plan",
        request_id=f"brain-bundle-plan:{bundle.client}:{bundle.digest.split(':', 1)[-1][:12]}",
        write=False,
    )
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        return _plan(context, bundle)


def _plan(context: KnowledgeRequestContext, bundle: BrainBundle) -> BundlePlan:
    slugs = [page.slug for page in bundle.pages]
    existing = {
        page.slug: page
        for page in scoped(BrainPage, context).filter(slug__in=slugs).order_by("slug")
    }
    claims_by_slug: dict[str, list[BrainClaim]] = {}
    if existing:
        for claim in (
            scoped(BrainClaim, context)
            .filter(page__slug__in=list(existing))
            .exclude(status=BrainClaim.Status.RETIRED)
            .select_related("page")
            .order_by("observed_at", "text", "source_ref", "confidence", "id")
        ):
            claims_by_slug.setdefault(claim.page.slug, []).append(claim)
    links = _existing_links(context, slugs)
    items: list[PlanItem] = []
    for page in bundle.pages:
        current = existing.get(page.slug)
        if current is None:
            items.append(PlanItem(slug=page.slug, page_type=page.page_type, state=STATE_NEW))
            continue
        if current.page_type != page.page_type:
            items.append(
                PlanItem(
                    slug=page.slug,
                    page_type=page.page_type,
                    state=STATE_CONFLICTING,
                    status=current.status,
                    reason=f"existing page is a {current.page_type} page",
                )
            )
            continue
        if current.status == BrainPage.Status.OPEN:
            items.append(
                PlanItem(
                    slug=page.slug,
                    page_type=page.page_type,
                    state=STATE_CONFLICTING,
                    status=current.status,
                    reason="existing page is retired and cannot be re-admitted",
                )
            )
            continue
        wanted = _conflict_projection(_bundle_projection(page))
        have = _conflict_projection(_row_projection(current, claims_by_slug.get(page.slug, ())))
        if wanted == have:
            items.append(
                PlanItem(
                    slug=page.slug,
                    page_type=page.page_type,
                    state=STATE_IDENTICAL,
                    status=current.status,
                )
            )
        else:
            items.append(
                PlanItem(
                    slug=page.slug,
                    page_type=page.page_type,
                    state=STATE_CONFLICTING,
                    status=current.status,
                    reason=_first_difference(wanted, have),
                )
            )

    # A link's database identity is (source, target, anchor): the unique constraint says
    # so. A bundle whose predicate disagrees with the stored row for that identity is a
    # conflict, because the loader never edits a row a person may already have decided.
    stored: dict[tuple[str, str, str], str | None] = {
        (source, target, anchor): predicate for (source, target, anchor, predicate) in links
    }
    wanted = {(link.source, link.target, link.anchor, link.predicate) for link in bundle.links}
    missing = 0
    present = 0
    link_conflicts: list[str] = []
    for source, target, anchor, predicate in wanted:
        key = (source, target, anchor)
        if key not in stored:
            missing += 1
        elif stored[key] == predicate:
            present += 1
        else:
            link_conflicts.append(
                f"{source} -> {target} ({anchor!r}) is stored with predicate "
                f"{stored[key]!r}, not {predicate!r}"
            )
    diff_hash = _diff_hash(bundle, items, links, slugs)
    return BundlePlan(
        client=bundle.client,
        digest=bundle.digest,
        actor_ref=bundle.actor_ref,
        items=tuple(items),
        links_missing=missing,
        links_present=present,
        link_conflicts=tuple(sorted(link_conflicts)),
        diff_hash=diff_hash,
        counts_by_type=bundle.counts_by_type,
        counts_by_group=bundle.counts_by_group,
    )


def _existing_links(
    context: KnowledgeRequestContext, slugs: Sequence[str]
) -> list[tuple[str, str, str, str | None]]:
    rows = (
        scoped(BrainLink, context)
        .filter(source_page__slug__in=list(slugs), target_page__slug__in=list(slugs))
        .select_related("source_page", "target_page")
        .order_by("source_page__slug", "target_page__slug", "anchor_text", "predicate")
    )
    return [
        (row.source_page.slug, row.target_page.slug, row.anchor_text, row.predicate)
        for row in rows
    ]


def _bundle_projection(page: BundlePage) -> dict[str, Any]:
    """The fields a load owns, in the shape both sides are compared in."""

    return {
        "page_type": page.page_type,
        "title": page.title,
        "body": page.body,
        "as_of": page.as_of,
        "folder": page.folder,
        "page_group": page.page_group,
        "confidence": page.confidence,
        "visibility": page.visibility,
        "review_ttl": page.review_ttl,
        "last_verified": page.last_verified,
        "supersedes": page.supersedes,
        "source_refs": _jsonable(page.source_refs),
        "facets": _jsonable(page.facets),
        "claims": _claims_projection(page.claims),
    }


def _row_projection(page: BrainPage, claims: Iterable[BrainClaim]) -> dict[str, Any]:
    return {
        "page_type": page.page_type,
        "title": page.title,
        "body": page.body,
        "as_of": page.as_of.astimezone(timezone.utc).isoformat(),
        "folder": page.folder or "",
        "page_group": page.page_group or "",
        "confidence": page.confidence or "",
        "visibility": page.visibility or "",
        "review_ttl": page.review_ttl,
        "last_verified": page.last_verified.isoformat() if page.last_verified else None,
        "supersedes": page.supersedes or "",
        "source_refs": _jsonable(page.source_refs),
        "facets": _jsonable(page.facets),
        "claims": _claims_projection(
            [
                {
                    "text": claim.text,
                    "source_ref": claim.source_ref,
                    "observed_at": claim.observed_at.astimezone(timezone.utc).isoformat(),
                    "confidence": claim.confidence,
                }
                for claim in claims
            ]
        ),
    }


def _claims_projection(claims: Iterable[Any]) -> list[dict[str, str]]:
    rows = []
    for claim in claims:
        if isinstance(claim, Mapping):
            rows.append(
                {
                    "text": str(claim["text"]),
                    "source_ref": str(claim["source_ref"]),
                    "observed_at": str(claim["observed_at"]),
                    "confidence": str(claim["confidence"] or ""),
                }
            )
        else:
            rows.append(
                {
                    "text": claim.text,
                    "source_ref": claim.source_ref,
                    "observed_at": claim.observed_at,
                    "confidence": claim.confidence,
                }
            )
    return sorted(rows, key=lambda row: (row["observed_at"], row["text"], row["source_ref"], row["confidence"]))


#: Page state a person decides after a load. Excluded from the conflict projection so a
#: filing (``brain_links.file_page``) or a role decision (``brain_roles.set_page_role``)
#: never turns a slug the loader wrote into a slug the loader calls conflicting. The
#: ``diff_hash`` is a function of the bundle and of each slug's state/status, not of the
#: stored content, so a filing or a role decision changes neither the plan nor the hash. An
#: acceptance does move the hash, because the hash covers each slug's status; and the loader
#: writes nothing for an ``identical`` page, which is what keeps a decided field decided.
_CONFLICT_EXCLUDED = frozenset({"folder"})


def _conflict_projection(projection: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in projection.items() if key not in _CONFLICT_EXCLUDED}


def _first_difference(wanted: Mapping[str, Any], have: Mapping[str, Any]) -> str:
    differing = sorted(key for key in wanted if wanted[key] != have.get(key))
    return "differs in " + ", ".join(differing)


def _jsonable(value: Any) -> Any:
    """JSON-normalised value, so two sides of a comparison cannot differ by tuple/dict type."""

    import json

    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _diff_hash(
    bundle: BrainBundle,
    items: Sequence[PlanItem],
    links: Sequence[tuple[str, str, str, str | None]],
    slugs: Sequence[str],
) -> str:
    """sha256 over the bundle digest and this organization's state for the bundle's rows."""

    import json

    lines = [
        f"schema|{BUNDLE_SCHEMA}",
        f"client|{bundle.client}",
        f"bundle|{bundle.digest}",
    ]
    by_slug = bundle.by_slug
    for item in sorted(items, key=lambda row: row.slug):
        projection = _bundle_projection(by_slug[item.slug])
        content = hashlib.sha256(
            json.dumps(projection, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        lines.append(f"page|{item.slug}|{item.status}|{item.state}|{content}")
    for source, target, anchor, predicate in sorted(
        links, key=lambda row: (row[0], row[1], row[2], row[3] or "")
    ):
        lines.append(f"link|{source}|{target}|{anchor}|{predicate or ''}")
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# writing: proposals only
# ---------------------------------------------------------------------------


def apply_bundle(
    bundle: BrainBundle,
    *,
    organization: Any,
    expected_diff_hash: str,
) -> dict[str, Any]:
    """Write the bundle's missing pages, claims and links as proposals.

    The reviewed ``diff_hash`` is re-derived inside the transaction: a state change
    between the dry run and the apply refuses the write instead of landing on it.
    """

    reviewed = str(expected_diff_hash or "").strip()
    if not reviewed:
        raise BrainBundleHashMismatch(
            "apply requires the diff_hash the dry run printed; nothing was written"
        )
    context = _system_context(
        organization,
        actor_id=f"system:{BUNDLE_CLIENT_NAMESPACE}:{bundle.client}",
        purpose="brain-bundle-apply",
        request_id=f"brain-bundle-apply:{bundle.client}:{bundle.digest.split(':', 1)[-1][:12]}",
        write=True,
    )
    _validate_context(context, write=True)
    alias = current_tenant_db_alias()
    counts = {
        "pages_created": 0,
        "claims_created": 0,
        "links_created": 0,
        "pages_unchanged": 0,
    }
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        plan = _plan(context, bundle)
        if plan.diff_hash != reviewed:
            raise BrainBundleHashMismatch(
                "the organization's Brain changed since the reviewed dry run; "
                f"reviewed={reviewed} current={plan.diff_hash}; nothing was written"
            )
        if plan.conflicts:
            names = ", ".join(item.slug for item in plan.conflicts[:10])
            raise BrainBundleConflict(
                f"{len(plan.conflicts)} slug(s) already exist with different content: {names}; "
                "nothing was written"
            )
        if plan.link_conflicts:
            raise BrainBundleConflict(
                f"{len(plan.link_conflicts)} link(s) already exist with a different predicate: "
                + "; ".join(plan.link_conflicts[:5])
                + "; nothing was written"
            )
        counts["pages_unchanged"] = plan.counts[STATE_IDENTICAL]
        new_items = [item for item in plan.items if item.state == STATE_NEW]
        for item in new_items:
            spec = bundle.by_slug[item.slug]
            brain_review.propose_page(
                context,
                page_type=spec.page_type,
                title=spec.title,
                slug=spec.slug,
                body=spec.body,
                as_of=datetime.fromisoformat(spec.as_of),
                author_kind=BrainPage.AuthorKind.SYSTEM,
                author_ref=bundle.actor_ref,
                folder=spec.folder,
                claims=spec.claims_payload(),
            )
            page = scoped(BrainPage, context).get(slug=spec.slug)
            _write_page_state(page, spec)
            counts["pages_created"] += 1
            counts["claims_created"] += len(spec.claims)
        counts["links_created"] = _write_missing_links(context, bundle, plan, slugs=[page.slug for page in bundle.pages])
    return {
        "client": bundle.client,
        "digest": bundle.digest,
        "actor_ref": bundle.actor_ref,
        "organization_id": str(context.organization_id),
        "diff_hash": plan.diff_hash,
        **counts,
        "next_step": plan.next_step_line,
    }


def _write_page_state(page: BrainPage, spec: BundlePage) -> None:
    """The page state ``propose_page`` does not take, inside the run's transaction."""

    page.page_group = spec.page_group
    page.confidence = spec.confidence
    page.visibility = spec.visibility
    page.review_ttl = spec.review_ttl
    page.last_verified = date.fromisoformat(spec.last_verified) if spec.last_verified else None
    page.supersedes = spec.supersedes
    page.source_refs = _jsonable(spec.source_refs)
    page.facets = _jsonable(spec.facets)
    page.roles = spec.proposal_roles()
    page.save(
        update_fields=[
            "page_group",
            "confidence",
            "visibility",
            "review_ttl",
            "last_verified",
            "supersedes",
            "source_refs",
            "facets",
            "roles",
            "updated_at",
        ]
    )


def write_missing_links(
    context: KnowledgeRequestContext,
    *,
    links: Sequence[BundleLink],
    slugs: Sequence[str],
) -> int:
    """Insert the bundle links an organization lacks, by the loader's own identity.

    The ONE link writer for a bundle: a load and a second-load delta both call it, so the
    identity, the insert-only rule and the refusals cannot drift apart. Identity is
    ``(source_page, target_page, anchor_text)``; insert-only, so a row that already exists is
    never updated (a decided link keeps its status, a retracted one is never revived). A typed
    predicate is written ``proposed`` through :func:`brain_links.write_typed_link`; an untyped
    relation is a bare row whose relation lives in ``anchor_text``. A stored identity with a
    different predicate, or an endpoint with no page, refuses rather than being skipped.
    """

    from . import brain_links

    stored: dict[tuple[str, str, str], str | None] = {
        (source, target, anchor): predicate
        for (source, target, anchor, predicate) in _existing_links(context, slugs)
    }
    pages = {
        page.slug: page
        for page in scoped(BrainPage, context).filter(slug__in=list(slugs))
    }
    written = 0
    for link in sorted(links, key=_link_sort_key):
        identity = (link.source, link.target, link.anchor)
        if identity in stored:
            if stored[identity] != link.predicate:
                raise BrainBundleConflict(
                    f"link {link.source!r} -> {link.target!r} is stored with predicate "
                    f"{stored[identity]!r}, not {link.predicate!r}; nothing else was written"
                )
            continue
        source, target = pages.get(link.source), pages.get(link.target)
        if source is None or target is None:
            raise BrainBundleConflict(
                f"link {link.source!r} -> {link.target!r} has no page after the page writes; "
                "nothing else was written"
            )
        if link.predicate:
            brain_links.write_typed_link(
                context.organization_id,
                source_slug=link.source,
                target_slug=link.target,
                predicate=link.predicate,
                anchor_text=link.anchor,
                status="proposed",
            )
        else:
            BrainLink(
                organization_id=context.organization_id,
                source_page=source,
                target_page=target,
                anchor_text=link.anchor,
            ).save()
        stored[identity] = link.predicate
        written += 1
    return written


def _write_missing_links(
    context: KnowledgeRequestContext, bundle: BrainBundle, plan: BundlePlan, *, slugs: Sequence[str]
) -> int:
    """A load's links: the shared writer, over the bundle's own link rows."""

    return write_missing_links(context, links=bundle.links, slugs=slugs)


# ---------------------------------------------------------------------------
# exporting: the organization's Brain as the canonical file
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BundleExport:
    """One organization's Brain as a canonical bundle, with what it counted."""

    document: Mapping[str, Any]
    digest: str
    page_count: int
    link_count: int
    counts_by_type: Mapping[str, int]
    counts_by_group: Mapping[str, int]
    counts_by_status: Mapping[str, int]
    legacy_page_types: tuple[str, ...]
    pages_excluded: int
    links_to_excluded_pages: int
    claims_excluded: int
    links_excluded: int


def export_bundle_document(
    *, organization: Any, client: str, source_label: str = ""
) -> BundleExport:
    """Read one organization's Brain and return the canonical bundle for it.

    Refuses state the format cannot represent instead of dropping it: a digest that
    never saw a field is not a proof of losslessness.
    """

    context = _system_context(
        organization,
        actor_id=f"system:{BUNDLE_CLIENT_NAMESPACE}:{client}",
        purpose="brain-bundle-export",
        request_id=f"brain-bundle-export:{client}",
        write=False,
    )
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        every_page = list(scoped(BrainPage, context).order_by("slug"))
        # A retired page is history, not bundle data, exactly as a retired claim is excluded
        # below. It is EXCLUDED AND COUNTED rather than refused, because refusing it made the
        # whole export impossible for any organization that had ever retired a page -- and a
        # bundle that cannot be exported cannot be regenerated or curated again.
        retired_pages = [page for page in every_page if page.status == BrainPage.Status.OPEN]
        pages = [page for page in every_page if page.status != BrainPage.Status.OPEN]
        page_ids = [page.id for page in pages]
        retired_page_ids = [page.id for page in retired_pages]
        links_to_excluded_pages = 0
        all_links_among_every_page = list(
            scoped(BrainLink, context)
            .filter(
                source_page_id__in=[page.id for page in every_page],
                target_page_id__in=[page.id for page in every_page],
            )
            .select_related("source_page", "target_page")
            .order_by("source_page__slug", "target_page__slug", "anchor_text", "predicate")
        )
        retired_id_set = set(retired_page_ids)
        bundled_links = [
            link
            for link in all_links_among_every_page
            if link.source_page_id not in retired_id_set
            and link.target_page_id not in retired_id_set
        ]
        links_to_excluded_pages = len(all_links_among_every_page) - len(bundled_links)
        all_claims = list(
            scoped(BrainClaim, context)
            .filter(page_id__in=page_ids)
            .select_related("page")
            .order_by("page__slug", "observed_at", "text", "source_ref", "confidence", "id")
        )
        all_links = bundled_links
    # A decided-away row is history, not bundle data: a retired claim and a link a person
    # retracted or superseded are excluded, and the exclusion is counted in the provenance
    # so nothing disappears silently.
    claims = [claim for claim in all_claims if claim.status != BrainClaim.Status.RETIRED]
    links = [link for link in all_links if link.status not in _DECIDED_AWAY_LINK_STATUSES]

    unrepresentable: list[str] = []
    for page in pages:
        if page.business_metadata is not None:
            unrepresentable.append(
                f"page {page.slug!r} carries business_metadata, which the bundle has no field for"
            )
        if page.source_projection_id is not None:
            unrepresentable.append(
                f"page {page.slug!r} is a source-backed copy (source_projection_id), not native"
            )
    for link in links:
        for field_name in ("predicate_label", "as_of", "valid_to", "confidence"):
            if getattr(link, field_name) is not None:
                raise BrainBundleUnrepresentable(
                    f"link {link.source_page.slug!r} -> {link.target_page.slug!r} carries "
                    f"{field_name}, which the bundle cannot represent; nothing was exported"
                )
    if unrepresentable:
        raise BrainBundleUnrepresentable(
            f"{len(unrepresentable)} row(s) cannot be represented by the bundle: "
            + "; ".join(unrepresentable[:5])
            + ("; …" if len(unrepresentable) > 5 else "")
        )

    claims_by_slug: dict[str, list[BrainClaim]] = {}
    for claim in claims:
        claims_by_slug.setdefault(claim.page.slug, []).append(claim)

    page_documents = [
        {
            "slug": page.slug,
            "page_type": page.page_type,
            "title": page.title,
            "body": page.body,
            "as_of": page.as_of.astimezone(timezone.utc).isoformat(),
            "folder": page.folder or "",
            "page_group": page.page_group or PAGE_GROUPS.get(page.page_type, "evergreen"),
            "confidence": page.confidence or "",
            "visibility": page.visibility or "org",
            "review_ttl": page.review_ttl,
            "last_verified": page.last_verified.isoformat() if page.last_verified else None,
            "supersedes": page.supersedes or "",
            "source_refs": _jsonable(page.source_refs),
            "roles": _jsonable(page.roles),
            "facets": _jsonable(page.facets),
            "claims": [
                {
                    "text": claim.text,
                    "source_ref": claim.source_ref,
                    "observed_at": claim.observed_at.astimezone(timezone.utc).isoformat(),
                    "confidence": claim.confidence or "",
                    "status": claim.status,
                }
                for claim in claims_by_slug.get(page.slug, ())
            ],
            "status": page.status,
            "author": {"kind": page.author_kind, "ref": page.author_ref or ""},
        }
        for page in pages
    ]
    link_documents = [
        {
            "source": link.source_page.slug,
            "target": link.target_page.slug,
            "anchor": link.anchor_text,
            "predicate": link.predicate,
        }
        for link in links
    ]
    legacy = tuple(
        sorted({page.page_type for page in pages if page.page_type not in PAGE_CATALOG})
    )
    counts_by_type: dict[str, int] = {}
    counts_by_group: dict[str, int] = {}
    counts_by_status: dict[str, int] = {}
    for page in pages:
        counts_by_type[page.page_type] = counts_by_type.get(page.page_type, 0) + 1
        group = catalog_group(page.page_type)
        counts_by_group[group] = counts_by_group.get(group, 0) + 1
        counts_by_status[page.status] = counts_by_status.get(page.status, 0) + 1
    document = bundle_document(
        client=client,
        legacy_page_types=legacy,
        pages=page_documents,
        links=link_documents,
        provenance={
            "produced_at": datetime.now(timezone.utc).isoformat(),
            "produced_by": "export_brain_bundle",
            "source_label": source_label,
            "page_count": len(page_documents),
            "link_count": len(link_documents),
            "page_status": dict(sorted(counts_by_status.items())),
            # Three different exclusions, counted apart so a reader can tell them from the
            # decisions they record: a retired page, a link to one, and a decided-away row.
            "pages_excluded": len(retired_pages),
            "links_to_excluded_pages": links_to_excluded_pages,
            "claims_excluded": len(all_claims) - len(claims),
            "links_excluded": len(all_links) - len(links),
        },
    )
    return BundleExport(
        document=document,
        digest=document["provenance"]["digest"],
        page_count=len(page_documents),
        link_count=len(link_documents),
        counts_by_type=dict(sorted(counts_by_type.items())),
        counts_by_group=dict(sorted(counts_by_group.items())),
        counts_by_status=dict(sorted(counts_by_status.items())),
        legacy_page_types=legacy,
        pages_excluded=len(retired_pages),
        links_to_excluded_pages=links_to_excluded_pages,
        claims_excluded=len(all_claims) - len(claims),
        links_excluded=len(all_links) - len(links),
    )


__all__ = [
    "BUNDLE_SCHEMA",
    "BrainBundle",
    "BrainBundleConflict",
    "BrainBundleError",
    "BrainBundleHashMismatch",
    "BrainBundleInvalid",
    "BrainBundleUnrepresentable",
    "BundleExport",
    "BundlePlan",
    "REVIEW_QUEUE_NEXT_STEP",
    "STATE_CONFLICTING",
    "STATE_IDENTICAL",
    "STATE_NEW",
    "apply_bundle",
    "catalog_group",
    "bundle_document",
    "canonical_yaml",
    "digest_payload",
    "digest_view",
    "export_bundle_document",
    "fixture_path",
    "load_bundle",
    "parse_bundle",
    "plan_bundle",
    "require_client_slug",
    "write_missing_links",
]
