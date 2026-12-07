"""A client's Brain corpus: real client material, planned as Brain rows.

WHY THIS EXISTS
---------------
A Brain with three pages cannot fail. Every scale defect — the catalog's first
answer, the graph's deadline, backlink cost, citation resolution, ingestion
throughput — is invisible until the tenant's library looks like a client's. The
staging cell held a handful of pages, so the Brain work measured its read paths
against 5,000 locally seeded *synthetic* pages and staging never carried the load.

This module turns a client's real material (see
``scripts/build_client_corpus_manifest.py``) into a deterministic plan of pages,
documents, relationships and revisions. It does no I/O against the database: the
command that writes rows, and the test that checks the shapes, both read the same
plan, so a change in selection cannot silently change what a measurement means.

WHICH CLIENT. Nothing here names one. The client's words and identifiers — the
brand printed in a page body, the labeller keys, the slug prefix, the hash salt
and the methodology pages — arrive as a :class:`~organization_knowledge.corpus_spec.CorpusSpec`
loaded from ``fixtures/corpora/<corpus>.json``. A second corpus is a second spec
and the slug a caller passes, not a second planner.

WHAT IS REAL AND WHAT IS DERIVED
--------------------------------
Real (read from the client's own files, committed as a manifest):

* companies, their units, PMS vendor, size cohort, metro, state, prose summary and
  the source line that states the units;
* the 497 corrected unit estimates — each one is a real second revision of a real
  claim, with the correction method that produced it;
* metros and states with their TAM and penetration numbers;
* the client's own methodology, enrichment log, discrepancy post-mortem and plans.

Derived (computed here, never invented):

* page bodies and titles, from the fields above;
* aggregate concept pages, computed from the manifest;
* relationship edges (company -> metro -> state, customer -> company,
  concept -> source), which is what the graph walk and the backlinks read.

Nothing about a named individual is carried: no contact names, emails or phone
numbers. A page about a company is client business data; a page about a person is
personal data and does not belong in a corpus builder.

LABELLING
---------
Every row carries ``PROVIDER_KEY``/``PUBLISHER_KEY`` and every page slug starts
with ``SLUG_PREFIX``. A reader can therefore tell a corpus page from an ingested
one, and a measurement can report exactly which population it measured.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from .corpus_spec import ConceptSpec, CorpusSpec

#: Where every corpus's committed manifest lives, under this package.
FIXTURES_ROOT = Path(__file__).resolve().parent / "fixtures"

#: One fixed observation instant for rows whose source carries no timestamp. A
#: corpus must not drift with the clock or two runs cannot be compared.
OBSERVED_AT = datetime(2026, 3, 1, tzinfo=UTC)

#: Allocator shares. Real populations, scaled by ``--pages``, with the small
#: populations (metros, states, sources) capped at what actually exists.
SHARES = {
    "company": 0.55,
    "account": 0.18,
    "segment": 0.12,
    "state": 0.04,
    "source": 0.02,
    "concept": 0.09,
}


class CorpusRefused(ValueError):
    """The manifest cannot produce the corpus that was asked for."""


@dataclass(frozen=True)
class ClaimSpec:
    text: str
    source_ref: str
    confidence: str = "high"


@dataclass(frozen=True)
class RevisionSpec:
    version: int
    title: str
    body: str
    claims: tuple[ClaimSpec, ...]
    accepted_by: str
    reason: str


@dataclass(frozen=True)
class PageSpec:
    slug: str
    page_type: str
    title: str
    body: str
    folder: str
    claims: tuple[ClaimSpec, ...]
    revisions: tuple[RevisionSpec, ...]
    key: str


@dataclass(frozen=True)
class DocumentSpec:
    subject_ref: str
    name: str
    text: str
    payload: dict[str, Any]
    source_ref: str


@dataclass(frozen=True)
class RelationshipSpec:
    source_ref: str
    target_ref: str
    relationship_type: str


@dataclass(frozen=True)
class CorpusPlan:
    pages: tuple[PageSpec, ...]
    documents: tuple[DocumentSpec, ...]
    relationships: tuple[RelationshipSpec, ...]
    counts: dict[str, int]
    digest: str
    provenance: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {
            "digest": self.digest,
            "counts": self.counts,
            "pages": len(self.pages),
            "documents": len(self.documents),
            "relationships": len(self.relationships),
            "revisions": self.counts.get("page_revisions", 0),
        }


# ---------------------------------------------------------------------------
# Manifest loading
# ---------------------------------------------------------------------------


def _read_tsv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t", quotechar='"'))


@dataclass(frozen=True)
class Manifest:
    companies: tuple[dict[str, str], ...]
    corrections: dict[str, dict[str, str]]
    customers: tuple[dict[str, str], ...]
    metros: tuple[dict[str, str], ...]
    states: tuple[dict[str, str], ...]
    documents: tuple[dict[str, str], ...]
    provenance: dict[str, Any]


def fixtures_dir(spec: CorpusSpec, root: Path | None = None) -> Path:
    """The committed manifest directory for one corpus spec."""

    return (Path(root) if root is not None else FIXTURES_ROOT) / spec.manifest_dir


def load_manifest(spec: CorpusSpec, root: Path | None = None) -> Manifest:
    """Read the committed manifest. A missing manifest is a refusal, not an empty corpus."""

    base = Path(root) if root is not None else fixtures_dir(spec)
    companies = _read_tsv(base / "companies.tsv.gz")
    if not companies:
        raise CorpusRefused(
            f"no {spec.corpus} Brain manifest at {base}; run "
            "scripts/build_client_corpus_manifest.py to build one"
        )
    provenance: dict[str, Any] = {}
    provenance_path = base / "provenance.json"
    if provenance_path.is_file():
        provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    return Manifest(
        companies=tuple(companies),
        corrections={row["company_id"]: row for row in _read_tsv(base / "corrections.tsv.gz")},
        customers=tuple(_read_tsv(base / "customers.tsv.gz")),
        metros=tuple(_read_tsv(base / "metros.tsv.gz")),
        states=tuple(_read_tsv(base / "states.tsv.gz")),
        documents=tuple(_read_tsv(base / "documents.tsv.gz")),
        provenance=provenance,
    )


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


def corpus_id(seed: int, spec: CorpusSpec) -> str:
    return hashlib.sha256(f"{spec.hash_salt}:{int(seed)}".encode("utf-8")).hexdigest()[:10]


def corpus_slug_prefix(seed: int, spec: CorpusSpec) -> str:
    return f"{spec.slug_prefix}{corpus_id(seed, spec)}-"


def _corpus_subject(kind: str, seed: int, key: str, ordinal: int, spec: CorpusSpec) -> str:
    return f"{spec.hash_salt}:{corpus_id(seed, spec)}:{kind}:{key}:{ordinal:04d}"


def corpus_uuid(kind: str, seed: int, key: str, ordinal: int = 0, *, spec: CorpusSpec) -> uuid.UUID:
    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        _corpus_subject(kind, seed, key, ordinal, spec),
    )


def corpus_hash(kind: str, seed: int, key: str, ordinal: int = 0, *, spec: CorpusSpec) -> str:
    return hashlib.sha256(
        _corpus_subject(kind, seed, key, ordinal, spec).encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# Page bodies
# ---------------------------------------------------------------------------


def _int(value: Any) -> int:
    try:
        return int(float(str(value or "0").replace(",", "") or 0))
    except ValueError:
        return 0


def _fmt(value: Any) -> str:
    number = _int(value)
    return f"{number:,}" if number else "not stated"


def company_claims(
    row: dict[str, str], correction: dict[str, str] | None, spec: CorpusSpec
) -> tuple[ClaimSpec, ...]:
    name = row["name"]
    claims: list[ClaimSpec] = []
    units = _int(row["units"])
    if units:
        claims.append(
            ClaimSpec(
                text=f"{name} manages {units:,} units." + (
                    f" Recorded source: {row['units_source']}" if row.get("units_source") else ""
                ),
                source_ref=f"TAM_Company_Detail.csv#{row['company_id']}",
            )
        )
    if row.get("pms_vendor"):
        claims.append(
            ClaimSpec(
                text=f"{name} runs {row['pms_vendor']} as its property management system.",
                source_ref=f"TAM_Company_Detail.csv#{row['company_id']}.PMS_Vendor",
            )
        )
    if row.get("metro"):
        claims.append(
            ClaimSpec(
                text=f"{name} operates in the {row['metro']} metro.",
                source_ref=f"TAM_Company_Detail.csv#{row['company_id']}.Metro_Name",
            )
        )
    claims.append(
        ClaimSpec(
            text=(
                f"{name} is a {spec.brand} PMS customer."
                if row.get("is_customer") == "yes"
                else f"{name} is in the TAM and is not a {spec.brand} PMS customer."
            ),
            source_ref=(
                f"TAM_Company_Detail.csv#{row['company_id']}."
                f"{spec.manifest_columns['is_customer']}"
            ),
        )
    )
    if correction is not None:
        claims.append(
            ClaimSpec(
                text=(
                    f"{name}'s unit estimate was corrected from {_int(correction['units_old']):,} "
                    f"to {_int(correction['units_new']):,} using {correction['method'] or 'an unrecorded method'}."
                ),
                source_ref=f"TAM_Unit_Corrections.csv#{row['company_id']}",
                confidence="medium",
            )
        )
    return tuple(claims)


def company_body(
    row: dict[str, str], correction: dict[str, str] | None, spec: CorpusSpec
) -> str:
    lines = [
        f"# {row['name']}",
        "",
        row.get("summary") or f"{row['name']} is in the {spec.brand} TAM.",
        "",
        f"- Metro: {row.get('metro') or 'not mapped'} ({row.get('state_full') or row.get('state') or 'unknown state'})",
        f"- Units: {_fmt(row.get('units'))}" + (
            f" — {row['units_source']}" if row.get("units_source") else ""
        ),
        f"- Employees: {_fmt(row.get('employees'))}",
        f"- Size cohort: {row.get('size_cohort') or 'unclassified'}"
        f" · SFR classification: {row.get('sfr_classification') or 'unclassified'}",
        f"- Property management system: {row.get('pms_vendor') or 'not detected'}",
        f"- {spec.brand} customer: {'yes' if row.get('is_customer') == 'yes' else 'no'}",
    ]
    if row.get("year_established"):
        lines.append(f"- Established: {_int(row['year_established'])}")
    if correction is not None:
        lines += [
            "",
            "## Corrected estimate",
            "",
            f"The first estimate of {_int(correction['units_old']):,} units was corrected to "
            f"{_int(correction['units_new']):,} ({correction['change'] or 'change unrecorded'}), "
            f"method: {correction['method'] or 'unrecorded'}, tier: {correction['tier'] or 'unrecorded'}.",
        ]
    return "\n".join(lines)


def metro_claims(row: dict[str, str], spec: CorpusSpec) -> tuple[ClaimSpec, ...]:
    name = row["name"]
    return (
        ClaimSpec(
            text=(
                f"The {name} metro holds {_int(row['tam_companies']):,} TAM companies out of "
                f"{_int(row['total_companies']):,} tracked companies."
            ),
            source_ref=f"TAM_Metro_Model.csv#{row['metro_id']}",
        ),
        ClaimSpec(
            text=(
                f"{spec.brand} holds {_int(row['rv_customers']):,} customers in {name}, a penetration of "
                f"{float(row['rv_penetration'] or 0) * 100:.2f}%."
            ),
            source_ref=f"TAM_Metro_Model.csv#{row['metro_id']}.RV_Penetration",
        ),
        ClaimSpec(
            text=(
                f"{name} has {_int(row['tam_units_mapped']):,} TAM units mapped and "
                f"{_int(row['sfr_professionally_managed']):,} professionally managed SFR units."
            ),
            source_ref=f"TAM_Metro_Model.csv#{row['metro_id']}.TAM_Units_Mapped",
        ),
    )


def metro_body(row: dict[str, str], spec: CorpusSpec) -> str:
    return "\n".join(
        [
            f"# {row['name']}",
            "",
            f"TAM and {spec.brand} coverage for the {row['name']} metro (CBSA {row.get('cbsa') or 'unmapped'}).",
            "",
            f"- SFR renter units: {_fmt(row.get('sfr_renter_units'))}",
            f"- Professionally managed SFR units: {_fmt(row.get('sfr_professionally_managed'))}",
            f"- Tracked companies: {_fmt(row.get('total_companies'))}",
            f"- TAM companies: {_fmt(row.get('tam_companies'))}",
            f"- {spec.brand} customers: {_fmt(row.get('rv_customers'))}",
            f"- Penetration: {float(row.get('rv_penetration') or 0) * 100:.2f}%",
            f"- TAM units mapped: {_fmt(row.get('tam_units_mapped'))}",
            f"- {spec.brand} units: {_fmt(row.get('rv_units'))}",
        ]
    )


def state_claims(row: dict[str, str], spec: CorpusSpec) -> tuple[ClaimSpec, ...]:
    return (
        ClaimSpec(
            text=(
                f"{row['state']} has {_int(row['addressable_companies']):,} addressable companies out of "
                f"{_int(row['total_companies']):,} tracked companies."
            ),
            source_ref=f"TAM_State_Summary.csv#{row['state']}",
        ),
        ClaimSpec(
            text=(
                f"{row['state']} holds {_int(row['rv_customers']):,} {spec.brand} customers "
                f"({float(row['penetration_pct'] or 0):.2f}% penetration)."
            ),
            source_ref=f"TAM_State_Summary.csv#{row['state']}.Penetration_Pct",
        ),
    )


def state_body(row: dict[str, str], spec: CorpusSpec) -> str:
    return "\n".join(
        [
            f"# {row.get('state_full') or row['state']}",
            "",
            f"TAM summary for {row.get('state_full') or row['state']} ({row['state']}).",
            "",
            f"- Tracked companies: {_fmt(row.get('total_companies'))}",
            f"- Addressable companies: {_fmt(row.get('addressable_companies'))}",
            f"- {spec.brand} customers: {_fmt(row.get('rv_customers'))}",
            f"- Penetration: {float(row.get('penetration_pct') or 0):.2f}%",
            f"- Total units: {_fmt(row.get('total_units'))}",
            f"- Addressable units: {_fmt(row.get('addressable_units'))}",
            f"- Most common PMS: {row.get('top_pms_1') or 'not recorded'}",
        ]
    )


def customer_claims(row: dict[str, str], spec: CorpusSpec) -> tuple[ClaimSpec, ...]:
    name = row["name"]
    return (
        ClaimSpec(
            text=f"{name} manages {_int(row['units_managed']):,} units with {spec.brand}.",
            source_ref=f"hubspot_units_managed.csv#{row['customer_id']}.units_managed",
        ),
        ClaimSpec(
            text=(
                f"{name} had {_int(row['active_30']):,} active and {_int(row['occupied']):,} occupied "
                "units in the last 30 days."
            ),
            source_ref=f"hubspot_units_managed.csv#{row['customer_id']}.active_30",
            confidence="medium",
        ),
    )


def customer_body(row: dict[str, str], spec: CorpusSpec) -> str:
    return "\n".join(
        [
            f"# {row['name']}",
            "",
            f"{spec.brand} customer account{' in ' + row['metro'] if row.get('metro') else ''}.",
            "",
            f"- Units managed: {_fmt(row.get('units_managed'))}",
            f"- Active in last 30 days: {_fmt(row.get('active_30'))}",
            f"- Occupied units: {_fmt(row.get('occupied'))}",
            f"- Domain: {row.get('domain') or 'not recorded'}",
        ]
    )


def document_page(document: dict[str, str]) -> tuple[str, str, tuple[ClaimSpec, ...]]:
    body = document["body"]
    excerpt = " ".join(body.split())[:280]
    return (
        document["title"],
        body,
        (
            ClaimSpec(
                text=f"{document['title']} states: {excerpt}",
                source_ref=document["path"],
            ),
        ),
    )


def concepts_for(spec: CorpusSpec) -> tuple[tuple[str, str, str], ...]:
    """The client's own methodology pages, with the brand resolved.

    The text is the client's; only the word for the client is a placeholder, so a
    second corpus can carry its own methodology without copying this module.
    """

    return tuple(
        (entry.key, entry.title.format(brand=spec.brand), entry.definition.format(brand=spec.brand))
        for entry in spec.concepts
    )


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


def _allocate(pages: int, manifest: Manifest, concepts: int) -> dict[str, int]:
    """Split ``--pages`` across the real populations, capped by what exists."""

    available = {
        "company": len(manifest.companies),
        "account": len(manifest.customers),
        "segment": len(manifest.metros),
        "state": len(manifest.states),
        "source": len(manifest.documents),
        "concept": concepts,
    }
    counts: dict[str, int] = {}
    for kind, share in SHARES.items():
        counts[kind] = min(available[kind], int(round(pages * share)))
    # Fill any shortfall (a capped population) from companies, the only population
    # large enough to absorb it, and trim an over-allocation the same way.
    shortfall = pages - sum(counts.values())
    if shortfall > 0:
        counts["company"] = min(available["company"], counts["company"] + shortfall)
        shortfall = pages - sum(counts.values())
    if shortfall > 0:
        counts["account"] = min(available["account"], counts["account"] + shortfall)
    if shortfall > 0:
        # Still short: the real populations cannot reach the requested size. Say so
        # rather than repeat rows to hit a number.
        raise CorpusRefused(
            f"the manifest holds {sum(available.values())} distinct real subjects; "
            f"{pages} pages would require repeating them"
        )
    return counts


def build_plan(pages: int, seed: int, manifest: Manifest, spec: CorpusSpec) -> CorpusPlan:
    concepts = concepts_for(spec)
    counts = _allocate(int(pages), manifest, len(concepts))
    prefix = corpus_slug_prefix(seed, spec)
    author_ref = spec.author_ref
    page_specs: list[PageSpec] = []
    documents: list[DocumentSpec] = []
    slug_by_key: dict[str, str] = {}

    def add_page(spec: PageSpec, document: DocumentSpec) -> None:
        page_specs.append(spec)
        # Document identity is the SUBJECT, not the corpus: ``source_ref`` is the
        # citation target (the client's own file and row), and knowledge objects are
        # unique per (organization, provider, object_type, source_ref). A second seed
        # therefore reuses the same document population and adds only pages -- which
        # is the honest shape, because the documents describe the client's world, not
        # one run of the seeder.
        documents.append(document)
        slug_by_key[spec.key] = spec.slug

    companies = manifest.companies[: counts["company"]]
    for row in companies:
        key = f"company:{row['company_id']}"
        slug = f"{prefix}company-{row['company_id']}"
        correction = manifest.corrections.get(row["company_id"])
        claims = company_claims(row, correction, spec)
        body = company_body(row, correction, spec)
        revisions = [
            RevisionSpec(
                version=1,
                title=row["name"],
                body=body,
                claims=claims,
                accepted_by=author_ref,
                reason="initial corpus ingest from the TAM company detail export",
            )
        ]
        if correction is not None:
            revisions.append(
                RevisionSpec(
                    version=2,
                    title=row["name"],
                    body=body,
                    claims=claims,
                    accepted_by=author_ref,
                    reason=(
                        "unit estimate corrected from "
                        f"{_int(correction['units_old']):,} to {_int(correction['units_new']):,} "
                        f"({correction['method'] or 'method unrecorded'})"
                    ),
                )
            )
        add_page(
            PageSpec(
                slug=slug,
                page_type="company",
                title=row["name"],
                body=body,
                folder="companies",
                claims=claims,
                revisions=tuple(revisions),
                key=key,
            ),
            DocumentSpec(
                subject_ref=key,
                name=row["name"],
                text=body,
                payload={
                    "subject_type": "company",
                    "subject_id": row["company_id"],
                    "name": row["name"],
                    "text": " ".join(body.split())[:2000],
                },
                source_ref=f"TAM_Company_Detail.csv#{row['company_id']}",
            ),
        )

    for row in manifest.customers[: counts["account"]]:
        key = f"account:{row['customer_id']}"
        claims = customer_claims(row, spec)
        body = customer_body(row, spec)
        add_page(
            PageSpec(
                slug=f"{prefix}account-{row['customer_id']}",
                page_type="account",
                title=row["name"],
                body=body,
                folder="customers",
                claims=claims,
                revisions=(
                    RevisionSpec(1, row["name"], body, claims, author_ref, "corpus ingest from the customer export"),
                ),
                key=key,
            ),
            DocumentSpec(
                subject_ref=key,
                name=row["name"],
                text=body,
                payload={
                    "subject_type": "account",
                    "subject_id": row["customer_id"],
                    "name": row["name"],
                    "text": " ".join(body.split())[:2000],
                },
                source_ref=f"hubspot_units_managed.csv#{row['customer_id']}",
            ),
        )

    for row in manifest.metros[: counts["segment"]]:
        key = f"segment:{row['metro_id']}"
        claims = metro_claims(row, spec)
        body = metro_body(row, spec)
        add_page(
            PageSpec(
                slug=f"{prefix}segment-{row['metro_id']}",
                page_type="segment",
                title=row["name"],
                body=body,
                folder="markets",
                claims=claims,
                revisions=(RevisionSpec(1, row["name"], body, claims, author_ref, "corpus ingest from the metro model"),),
                key=key,
            ),
            DocumentSpec(
                subject_ref=key,
                name=row["name"],
                text=body,
                payload={
                    "subject_type": "segment",
                    "subject_id": row["metro_id"],
                    "name": row["name"],
                    "text": " ".join(body.split())[:2000],
                },
                source_ref=f"TAM_Metro_Model.csv#{row['metro_id']}",
            ),
        )

    for row in manifest.states[: counts["state"]]:
        key = f"state:{row['state']}"
        claims = state_claims(row, spec)
        body = state_body(row, spec)
        add_page(
            PageSpec(
                slug=f"{prefix}state-{row['state'].lower()}",
                page_type="segment",
                title=row.get("state_full") or row["state"],
                body=body,
                folder="states",
                claims=claims,
                revisions=(
                    RevisionSpec(1, row.get("state_full") or row["state"], body, claims, author_ref, "corpus ingest from the state summary"),
                ),
                key=key,
            ),
            DocumentSpec(
                subject_ref=key,
                name=row.get("state_full") or row["state"],
                text=body,
                payload={
                    "subject_type": "state",
                    "subject_id": row["state"],
                    "name": row.get("state_full") or row["state"],
                    "text": " ".join(body.split())[:2000],
                },
                source_ref=f"TAM_State_Summary.csv#{row['state']}",
            ),
        )

    for row in manifest.documents[: counts["source"]]:
        key = f"source:{row['doc_id']}"
        title, body, claims = document_page(row)
        add_page(
            PageSpec(
                slug=f"{prefix}source-{row['doc_id']}",
                page_type="source",
                title=title[:255],
                body=body,
                folder="sources",
                claims=claims,
                revisions=(RevisionSpec(1, title[:255], body, claims, author_ref, f"corpus ingest of {row['path']}"),),
                key=key,
            ),
            DocumentSpec(
                subject_ref=key,
                name=title[:255],
                text=body,
                payload={
                    "subject_type": "source_document",
                    "subject_id": row["doc_id"],
                    "name": title[:255],
                    "text": " ".join(body.split())[:2000],
                },
                source_ref=row["path"],
            ),
        )

    for index, (concept_key, title, definition) in enumerate(concepts[: counts["concept"]]):
        key = f"concept:{concept_key}"
        claims = (
            ClaimSpec(text=definition, source_ref=f"concept:{concept_key}"),
        )
        body = f"# {title}\n\n{definition}"
        add_page(
            PageSpec(
                slug=f"{prefix}concept-{concept_key}",
                page_type="concept",
                title=title,
                body=body,
                folder="method",
                claims=claims,
                revisions=(RevisionSpec(1, title, body, claims, author_ref, "corpus ingest of the client's own methodology"),),
                key=key,
            ),
            DocumentSpec(
                subject_ref=key,
                name=title,
                text=body,
                payload={
                    "subject_type": "concept",
                    "subject_id": concept_key,
                    "name": title,
                    "text": definition[:2000],
                },
                source_ref=f"concept:{concept_key}",
            ),
        )

    relationships = _relationships(companies, manifest, slug_by_key, page_specs, key_map={
        spec.key: spec for spec in page_specs
    })
    corpus_counts = {
        "companies": len(companies),
        "accounts": counts["account"],
        "segments": counts["segment"],
        "states": counts["state"],
        "sources": counts["source"],
        "concepts": counts["concept"],
        "page_revisions": sum(len(spec.revisions) for spec in page_specs),
        "claims": sum(len(spec.claims) for spec in page_specs),
        "two_revision_pages": sum(1 for spec in page_specs if len(spec.revisions) > 1),
        "relationships": len(relationships),
    }
    digest = _digest(page_specs, documents, relationships)
    return CorpusPlan(
        pages=tuple(page_specs),
        documents=tuple(documents),
        relationships=tuple(relationships),
        counts=corpus_counts,
        digest=digest,
        provenance=manifest.provenance,
    )


def _relationships(
    companies: Iterable[dict[str, str]],
    manifest: Manifest,
    slug_by_key: dict[str, str],
    page_specs: list[PageSpec],
    *,
    key_map: dict[str, PageSpec],
) -> list[RelationshipSpec]:
    """Real edges: company -> metro -> state, customer -> company, concept -> source.

    Only an edge whose both ends exist in this plan is emitted. A dangling edge is
    not a graph the product can walk, and inventing the missing endpoint would put
    a page in the corpus that no client document supports.
    """

    metro_key_by_name: dict[str, str] = {}
    state_key_by_name: dict[str, str] = {}
    for row in manifest.metros:
        metro_key_by_name[row["name"]] = f"segment:{row['metro_id']}"
    for row in manifest.states:
        state_key_by_name[row["state"]] = f"state:{row['state']}"

    edges: list[RelationshipSpec] = []
    seen: set[tuple[str, str, str]] = set()

    def add(source_key: str, target_key: str, kind: str) -> None:
        if source_key not in key_map or target_key not in key_map:
            return
        if source_key == target_key:
            return
        marker = (source_key, target_key, kind)
        if marker in seen:
            return
        seen.add(marker)
        edges.append(RelationshipSpec(source_key, target_key, kind))

    for row in companies:
        company_key = f"company:{row['company_id']}"
        metro_key = metro_key_by_name.get(row.get("metro") or "")
        if metro_key:
            add(company_key, metro_key, "operates_in_market")
            state_key = state_key_by_name.get(row.get("state") or "")
            if state_key:
                add(metro_key, state_key, "located_in_state")

    company_ids = {row["company_id"] for row in companies}
    for row in manifest.customers:
        if row.get("company_id") in company_ids:
            add(f"account:{row['customer_id']}", f"company:{row['company_id']}", "is_customer_of")
        metro_key = metro_key_by_name.get(row.get("metro") or "")
        if metro_key:
            add(f"account:{row['customer_id']}", metro_key, "serves_market")

    # The client's own methodology pages are the targets a reader follows when a
    # company page raises a question (what is this cohort, why was this estimate
    # revised). Wiring them is what makes the graph a library rather than a list.
    for row in companies:
        company_key = f"company:{row['company_id']}"
        add(company_key, "concept:tam-definition", "described_by")
        if row["company_id"] in manifest.corrections:
            add(company_key, "concept:unit-corrections", "revised_by")

    concept_keys = [spec.key for spec in page_specs if spec.key.startswith("concept:")]
    source_keys = [spec.key for spec in page_specs if spec.key.startswith("source:")]
    for index, concept_key in enumerate(concept_keys):
        for source_key in source_keys:
            add(concept_key, source_key, "derived_from")
        if index < len(source_keys):
            add(source_keys[index], concept_key, "supports")
    return edges


def _digest(
    pages: Iterable[PageSpec],
    documents: Iterable[DocumentSpec],
    relationships: Iterable[RelationshipSpec],
) -> str:
    """A digest of what would be written, so a dry run and an apply compare.

    It hashes identity and content, not row counts alone: two corpora with the same
    number of pages but different companies must not share a digest, or the apply
    gate would pass a corpus nobody reviewed.
    """

    digest = hashlib.sha256()
    for spec in sorted(pages, key=lambda item: item.slug):
        digest.update(spec.slug.encode("utf-8"))
        for revision in sorted(spec.revisions, key=lambda item: item.version):
            digest.update(f"|v{revision.version}|{revision.title}|{revision.body}".encode("utf-8"))
            for claim in revision.claims:
                digest.update(f"|c:{claim.text}|{claim.source_ref}".encode("utf-8"))
    for document in sorted(documents, key=lambda item: item.subject_ref):
        digest.update(f"|d:{document.subject_ref}|{document.name}".encode("utf-8"))
    for edge in sorted(relationships, key=lambda item: (item.source_ref, item.target_ref, item.relationship_type)):
        digest.update(f"|e:{edge.source_ref}|{edge.target_ref}|{edge.relationship_type}".encode("utf-8"))
    return digest.hexdigest()
