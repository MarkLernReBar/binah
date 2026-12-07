"""The one declared bridge between ``object_type`` labels and the Brain taxonomy.

Two vocabularies already exist in this repository and this module does not add a
third one:

* :data:`wiki_catalog_contracts.BusinessType` is the Brain's **content taxonomy**
  (the closed core kinds). It is the vocabulary a surface groups by.
* ``object_type`` is a **provider's own label** for the record it published. It is
  free text in ``KnowledgeObject``, ``AcceptedKnowledgeProjection`` and
  ``KnowledgeIdentityProjection``, and every call site used to invent its own
  literal.

:func:`classify_object_type` is the only bridge between them. It is total over the
values the library actually writes (see ``DECLARED_OBJECT_TYPES``) and every other
value is *unmapped*: reported by name, never silently folded into ``unclassified``.

Level 1 and Level 2
-------------------

**Level 1, core kinds.** The closed, behaviour-bearing set. It is read from
``BusinessType`` rather than restated, so there is exactly one declaration of it.
``company`` stays a legal *wire* value for rows written before the 2026-10-26
ruling, but it is an alias of ``account``: one class, one group.

**Level 2, per-organization vocabulary.** A tenant may name its own subjects
("Portfolio Company", "Fund", "LP") and map each to one core kind plus a display
label. Those rows live in ``KnowledgeObjectTypeLabel``, one per organization and
label. An unmapped tenant label is refused by name at a write and reported by
name at a read; it never becomes ``unclassified`` by silence.

Changing the Level 1 set is a decision plus an additive migration and a contract
``schema_version`` bump, never a configuration edit.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

from .brain_ontology import (
    CORE_PREDICATES,
    ONTOLOGY_KIND_ALIASES,
    ROLE_VOCABULARY,
    ontology_kind,
)
from .wiki_catalog_contracts import BusinessType

#: The Brain's closed content taxonomy, in contract order. ``company`` is excluded
#: because it is a legacy alias of ``account`` (Mark, 2026-10-26), and
#: ``unclassified`` is excluded because it is an outcome of classification, never
#: a kind a record may declare.
CORE_KINDS: tuple[str, ...] = tuple(
    kind for kind in get_args(BusinessType) if kind not in {"company", "unclassified"}
)

#: Legal wire values that are not core kinds. They keep resolving for data already
#: written, and normalise to the canonical kind in this one function.
WIRE_ALIASES: Mapping[str, str] = {"company": "account"}

#: The role vocabulary and the ontology alias map (``account`` and ``company`` resolve to
#: ``organization``, ``outcome`` to ``event``), declared once in :mod:`brain_ontology`
#: and exposed here next to the closed kinds. Neither changes the wire's closed
#: ``BusinessType`` and neither changes what :func:`classify_catalog_kind` returns:
#: ``ontology_kind`` is a separate, read-only resolution for callers that group by role.
ROLES: tuple[str, ...] = ROLE_VOCABULARY
KIND_ALIASES: Mapping[str, str] = ONTOLOGY_KIND_ALIASES
RELATIONSHIP_PREDICATES: tuple[str, ...] = CORE_PREDICATES

#: A human-visible description of each core kind. It is the choice set a Jev
#: proposal judges against and the table the vocabulary doc renders.
CORE_KIND_DESCRIPTIONS: Mapping[str, str] = {
    "account": "A commercial entity the organization works with or about: a company, "
    "portfolio company, deal, order, invoice or managed property.",
    "person": "A person: a contact, lead, buyer or counterparty.",
    "segment": "A market, portfolio or customer segment that groups subjects.",
    "concept": "A product, methodology or topic the organization explains.",
    "fact": "A discrete statement the library holds as knowledge, including notes and "
    "derived findings.",
    "play": "A playbook: a reusable motion framework.",
    "brief": "A governed motion brief.",
    "outcome": "A decided result, verdict or terminal status, including research and "
    "integration outcomes.",
    "source": "A document, evidence source or transcript the library reads.",
    "agent": "An agent the organization operates.",
}

#: The value classification returns when no declared kind and no tenant label
#: matches. It is never accepted at a write boundary.
UNMAPPED = "unmapped"

#: Only a confirmed tenant label classifies a read. A Jev proposal is stored with
#: status ``proposed`` and never resolves until a human confirms it.
LABEL_PROPOSED = "proposed"
LABEL_CONFIRMED = "confirmed"

#: Why a record landed on the kind it did. ``unmapped`` and ``needs_home`` are
#: different defects and the caller must be able to tell them apart.
CAUSE_CORE_KIND = "core_kind"
CAUSE_WIRE_ALIAS = "wire_alias"
CAUSE_DECLARED = "declared"
CAUSE_TENANT_LABEL = "tenant_label"
CAUSE_UNMAPPED = "unmapped"
CAUSE_NEEDS_HOME = "needs_home"

ObjectTypeClass = Literal["subject", "record", "view"]


class UnsupportedObjectType(ValueError):
    """An ``object_type`` no declaration and no tenant label maps to a core kind."""

    def __init__(self, value: str, *, declared: tuple[str, ...], tenant_labels=()) -> None:
        self.value = value
        self.declared = declared
        self.tenant_labels = tuple(tenant_labels)
        message = f"Unsupported object type {value!r}. Declared types: {', '.join(declared)}."
        if self.tenant_labels:
            message += f" Organization labels: {', '.join(self.tenant_labels)}."
        message += (
            " Add the label to this organization's knowledge vocabulary"
            " (organization_knowledge_objecttypelabel) or publish a declared type."
        )
        super().__init__(message)


@dataclass(frozen=True)
class ObjectTypeDeclaration:
    """One provider ``object_type`` the library may write, and what it means."""

    value: str
    core_kind: str
    description: str
    owner: str
    classification: ObjectTypeClass
    #: An alias of another declared value. Recorded, never merged here: the
    #: consolidation is a separately approved migration.
    alias_of: str | None = None


@dataclass(frozen=True)
class Classification:
    """The resolved core kind and which rule produced it."""

    kind: str
    cause: str

    @property
    def unmapped(self) -> bool:
        return self.cause == CAUSE_UNMAPPED


#: Every ``object_type`` value found at a knowledge write boundary, enumerated from
#: the code (``services.publish``, ``lifecycle.publish_accepted``,
#: ``identity_access.resolve_identity_projection``) and from the providers and
#: seeds that call them. Descriptions are the reason a reviewer can check the
#: mapping rather than trust it.
#:
#: ``alias_of`` marks the consolidation candidates named in the inventory. They
#: stay independent values until a separate, approved retirement merges them.
DECLARED_OBJECT_TYPES: tuple[ObjectTypeDeclaration, ...] = (
    # --- commercial subjects -------------------------------------------------
    ObjectTypeDeclaration(
        "account",
        "account",
        "CRM account or portfolio company; the durable commercial subject.",
        "integrations_layer",
        "subject",
    ),
    ObjectTypeDeclaration(
        "company",
        "account",
        "Legacy spelling of account; a legal wire value and an alias, not a group.",
        "integrations_layer",
        "subject",
        alias_of="account",
    ),
    ObjectTypeDeclaration(
        "companies",
        "account",
        "CRM provider plural spelling of company; alias candidate.",
        "integrations_layer",
        "subject",
        alias_of="account",
    ),
    ObjectTypeDeclaration(
        "company_research",
        "account",
        "Research facts about a company, keyed to that company.",
        "research_tables",
        "subject",
    ),
    ObjectTypeDeclaration(
        "deal",
        "account",
        "CRM deal; a commercial subject owned under an account.",
        "integrations_layer",
        "subject",
        alias_of="account",
    ),
    ObjectTypeDeclaration(
        "deals",
        "account",
        "CRM provider plural spelling of deal; alias candidate.",
        "integrations_layer",
        "subject",
        alias_of="account",
    ),
    ObjectTypeDeclaration(
        "organization",
        "account",
        "Quote-to-cash root organization identity anchor.",
        "quote_to_cash_engine",
        "subject",
    ),
    ObjectTypeDeclaration(
        "legal_entity",
        "account",
        "Quote-to-cash legal entity identity anchor.",
        "quote_to_cash_engine",
        "subject",
    ),
    ObjectTypeDeclaration(
        "property",
        "account",
        "Quote-to-cash managed property; an asset subject under an entity.",
        "quote_to_cash_engine",
        "subject",
    ),
    ObjectTypeDeclaration(
        "order",
        "account",
        "Quote-to-cash order identity anchor.",
        "quote_to_cash_engine",
        "subject",
    ),
    ObjectTypeDeclaration(
        "invoice",
        "account",
        "Quote-to-cash invoice identity anchor.",
        "quote_to_cash_engine",
        "subject",
    ),
    # --- people --------------------------------------------------------------
    ObjectTypeDeclaration(
        "person",
        "person",
        "A person the library knows about.",
        "organization_knowledge",
        "subject",
    ),
    ObjectTypeDeclaration(
        "contact",
        "person",
        "CRM contact; a person. Alias candidate for person.",
        "integrations_layer",
        "subject",
        alias_of="person",
    ),
    ObjectTypeDeclaration(
        "contacts",
        "person",
        "CRM provider plural spelling of contact; alias candidate.",
        "integrations_layer",
        "subject",
        alias_of="person",
    ),
    ObjectTypeDeclaration(
        "lead",
        "person",
        "CRM lead; an unqualified person. Alias candidate for person.",
        "integrations_layer",
        "subject",
        alias_of="person",
    ),
    ObjectTypeDeclaration(
        "leads",
        "person",
        "CRM provider plural spelling of lead; alias candidate.",
        "integrations_layer",
        "subject",
        alias_of="person",
    ),
    # --- the remaining core kinds -------------------------------------------
    ObjectTypeDeclaration(
        "segment",
        "segment",
        "A market or portfolio segment the organization groups subjects by.",
        "organization_knowledge",
        "subject",
    ),
    ObjectTypeDeclaration(
        "concept",
        "concept",
        "A product or methodology concept the organization explains.",
        "organization_knowledge",
        "subject",
    ),
    ObjectTypeDeclaration(
        "fact",
        "fact",
        "A discrete statement the library holds as knowledge.",
        "organization_knowledge",
        "subject",
    ),
    ObjectTypeDeclaration(
        "play",
        "play",
        "A playbook: a reusable motion framework.",
        "organization_knowledge",
        "subject",
    ),
    ObjectTypeDeclaration(
        "brief",
        "brief",
        "A governed motion brief.",
        "organization_knowledge",
        "subject",
    ),
    ObjectTypeDeclaration(
        "outcome",
        "outcome",
        "A decided result or terminal verdict the library records.",
        "organization_knowledge",
        "record",
    ),
    ObjectTypeDeclaration(
        "source",
        "source",
        "A document or evidence source the library reads.",
        "organization_knowledge",
        "subject",
    ),
    ObjectTypeDeclaration(
        "agent",
        "agent",
        "An agent the organization operates.",
        "ai_agents",
        "subject",
    ),
    # --- authored pages and documents ---------------------------------------
    ObjectTypeDeclaration(
        "wiki_article",
        "concept",
        "An authored wiki article: the organization's own written method.",
        "organization_knowledge",
        "record",
    ),
    ObjectTypeDeclaration(
        "authored_article",
        "concept",
        "Catalog page kind for an authored article root.",
        "organization_knowledge",
        "view",
    ),
    ObjectTypeDeclaration(
        "okf_document",
        "source",
        "A governed document ingested through the OKF pipeline.",
        "organization_knowledge",
        "record",
    ),
    ObjectTypeDeclaration(
        "wiki_correction",
        "fact",
        "An operator correction routed into the review queue.",
        "organization_knowledge",
        "record",
    ),
    ObjectTypeDeclaration(
        "reflection",
        "fact",
        "A reflection finding proposed over the organization's knowledge.",
        "ai_agents",
        "record",
    ),
    # --- operational records -------------------------------------------------
    ObjectTypeDeclaration(
        "engagement",
        "fact",
        "A CRM engagement record about an account.",
        "integrations_layer",
        "record",
    ),
    ObjectTypeDeclaration(
        "account_note",
        "fact",
        "A note recorded against an account.",
        "integrations_layer",
        "record",
    ),
    ObjectTypeDeclaration(
        "data_movement_event",
        "outcome",
        "A recorded data-movement event and its terminal status.",
        "integrations_layer",
        "record",
    ),
    ObjectTypeDeclaration(
        "integration_outcome",
        "outcome",
        "An accepted integration terminal-outcome claim.",
        "integrations_layer",
        "record",
    ),
    ObjectTypeDeclaration(
        "integration_record",
        "outcome",
        "Fallback label for an integration record with no narrower type.",
        "integrations_layer",
        "record",
    ),
    ObjectTypeDeclaration(
        "capability_action",
        "outcome",
        "A governed capability action recorded in the effect ledger.",
        "organization_knowledge",
        "record",
    ),
    ObjectTypeDeclaration(
        "capability_invocation_receipt",
        "outcome",
        "A capability invocation receipt recorded as an outcome claim.",
        "organization_knowledge",
        "record",
    ),
    ObjectTypeDeclaration(
        "capability_outcome",
        "outcome",
        "An accepted terminal outcome of a governed capability invocation, published "
        "from its invocation receipt.",
        "ai_agents",
        "record",
    ),
    ObjectTypeDeclaration(
        "action_knowledge_lineage",
        "fact",
        "The lineage record stating which accepted claims informed a capability "
        "outcome; a derived fact about the outcome, never the outcome itself.",
        "ai_agents",
        "record",
    ),
    ObjectTypeDeclaration(
        "aria_action_outcome",
        "outcome",
        "An Aria-governed action outcome.",
        "ai_agents",
        "record",
    ),
    ObjectTypeDeclaration(
        "research_stage_result",
        "outcome",
        "A terminal research stage result.",
        "research_tables",
        "record",
    ),
    ObjectTypeDeclaration(
        "research_run",
        "outcome",
        "A research run recorded as an outcome subject.",
        "research_tables",
        "record",
    ),
    ObjectTypeDeclaration(
        "research_outcome",
        "outcome",
        "An accepted research terminal-outcome claim.",
        "research_tables",
        "record",
    ),
    ObjectTypeDeclaration(
        "research_object",
        "outcome",
        "A native research-object effect receipt.",
        "integrations_layer",
        "record",
    ),
    # --- conversation and uploaded-document intake ---------------------------
    ObjectTypeDeclaration(
        "conversation_transcript",
        "source",
        "A conversation transcript the library reads; the evidence source that "
        "interaction claims are derived from.",
        "brain_training",
        "record",
    ),
    ObjectTypeDeclaration(
        "conversation_interaction",
        "fact",
        "One claim derived from a conversation transcript: a decision rationale, "
        "objection, commitment, escalation reason or next step.",
        "brain_training",
        "record",
    ),
    ObjectTypeDeclaration(
        "motion_brief_upload",
        "brief",
        "An uploaded motion brief, held as intake evidence until an operator "
        "accepts the candidate compiled from it.",
        "ai_agents",
        "record",
    ),
    # --- provider-lens and fixture records ----------------------------------
    ObjectTypeDeclaration(
        "identity_source",
        "source",
        "A source reference used by identity resolution.",
        "organization_knowledge",
        "record",
    ),
    ObjectTypeDeclaration(
        "offering_guidance",
        "fact",
        "Guidance about an offering, used as context-profile lens content.",
        "brain_training",
        "record",
    ),
    ObjectTypeDeclaration(
        "organization_guidance",
        "fact",
        "Guidance about the organization, used as context-profile lens content.",
        "brain_training",
        "record",
    ),
    ObjectTypeDeclaration(
        "brain_page",
        "fact",
        "A native Brain page's accepted prose, published for the motions that read "
        "accepted knowledge.",
        "organization_knowledge",
        "record",
    ),
    ObjectTypeDeclaration(
        "brain_claim",
        "fact",
        "One accepted Brain claim on a native page, published beside the page's own "
        "prose claim.",
        "organization_knowledge",
        "record",
    ),
    ObjectTypeDeclaration(
        "research_subject",
        "fact",
        "A research fact keyed to the subject it describes.",
        "research_tables",
        "record",
    ),
    ObjectTypeDeclaration(
        "state",
        "segment",
        "A geography (US state) a corpus page reports on; a market segment.",
        "organization_knowledge",
        "subject",
    ),
    ObjectTypeDeclaration(
        "supply_bundle",
        "source",
        "A research supply bundle: the collected evidence and candidates a campaign "
        "assembles before contacts are resolved.",
        "research_tables",
        "subject",
    ),
    ObjectTypeDeclaration(
        "research_account",
        "account",
        "A research account row: the company entity a research campaign tracks.",
        "research_tables",
        "subject",
    ),
    ObjectTypeDeclaration(
        "property_type",
        "concept",
        "A category of property the organization researches or serves: multifamily, "
        "office, retail, industrial.",
        "research_tables",
        "subject",
    ),
    ObjectTypeDeclaration(
        "market",
        "segment",
        "A market, geography or territory the organization serves or researches.",
        "research_tables",
        "subject",
    ),
    ObjectTypeDeclaration(
        "software_product",
        "concept",
        "A software product the organization knows about.",
        "research_tables",
        "subject",
    ),
    ObjectTypeDeclaration(
        "fixture_document",
        "fact",
        "Scale-fixture document; a seeded record, never production knowledge.",
        "organization_knowledge",
        "record",
    ),
    ObjectTypeDeclaration(
        "agent_context_fixture",
        "fact",
        "Alpha-local fixture claim; a seeded record, never production knowledge.",
        "organization_knowledge",
        "record",
    ),
    ObjectTypeDeclaration(
        "staging_evaluation_guidance",
        "fact",
        "Staging evaluation guidance fixture used by the agentic flow benchmark.",
        "ai_agents",
        "record",
    ),
    ObjectTypeDeclaration(
        "health_probe",
        "fact",
        "Canned judgment-health probe statement; never production knowledge.",
        "organization_knowledge",
        "record",
    ),
)

#: The declared provider labels in one lookup. Built once so the write boundary and
#: the catalog read cannot disagree.
PROVIDER_OBJECT_TYPES: Mapping[str, str] = {
    declaration.value: declaration.core_kind for declaration in DECLARED_OBJECT_TYPES
}

#: The alias groups recorded in the inventory. They are *not* merged: each value
#: still resolves through ``PROVIDER_OBJECT_TYPES``, and retiring one is a separate
#: decision with its own additive backfill.
CONSOLIDATION_CANDIDATES: Mapping[str, tuple[str, ...]] = {
    "account": ("account", "company", "companies", "deal", "deals"),
    "person": ("person", "contact", "contacts", "lead", "leads"),
}


@dataclass
class ClassificationReport:
    """How one read classified its pages, with the two unclassified causes apart.

    ``needs_home`` is a page that genuinely has no kind or folder (the Brain index,
    for one). ``unmapped`` is a defect: the page's provider label resolves through
    nothing this organization declared. Conflating the two is the bug this class
    exists to make visible, so a read reports them as different numbers with the
    offending labels named.
    """

    mapped: int = 0
    needs_home: int = 0
    unmapped: int = 0
    unmapped_values: Counter[str] = field(default_factory=Counter)

    def observe(self, raw_kind: str | None, classification: Classification) -> None:
        if classification.cause == CAUSE_UNMAPPED:
            self.unmapped += 1
            self.unmapped_values[str(raw_kind or "")] += 1
        elif classification.kind == UNMAPPED:
            self.needs_home += 1
        else:
            self.mapped += 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "mapped": self.mapped,
            "needs_home": self.needs_home,
            "unmapped": self.unmapped,
            "unmapped_values": dict(sorted(self.unmapped_values.items())),
        }


def _check_declarations() -> None:
    """Fail at import if the declaration table contradicts itself."""

    seen: set[str] = set()
    for declaration in DECLARED_OBJECT_TYPES:
        if declaration.value in seen:
            raise RuntimeError(f"duplicate object type declaration {declaration.value!r}")
        seen.add(declaration.value)
        if declaration.core_kind not in CORE_KINDS:
            raise RuntimeError(
                f"object type {declaration.value!r} maps to unknown core kind"
                f" {declaration.core_kind!r}"
            )
        if not declaration.description.strip():
            raise RuntimeError(f"object type {declaration.value!r} has no description")
        if declaration.value in CORE_KINDS and declaration.core_kind != declaration.value:
            raise RuntimeError(
                f"core kind {declaration.value!r} must map to itself, not"
                f" {declaration.core_kind!r}"
            )


_check_declarations()
if set(CORE_KIND_DESCRIPTIONS) != set(CORE_KINDS):
    raise RuntimeError("CORE_KIND_DESCRIPTIONS must describe exactly the core kinds")


def declared_object_types() -> tuple[str, ...]:
    """Every provider label a write may use, for a refusal message or a test."""

    return tuple(declaration.value for declaration in DECLARED_OBJECT_TYPES)


def load_organization_labels(organization_id: uuid.UUID | str) -> dict[str, str]:
    """The organization's Level 2 vocabulary as ``{label_key: core_kind}``."""

    from tenancy.connection_manager import current_tenant_db_alias

    from .models import KnowledgeObjectTypeLabel

    return dict(
        KnowledgeObjectTypeLabel.objects.using(current_tenant_db_alias())
        .filter(organization_id=organization_id, status=LABEL_CONFIRMED)
        .values_list("label_key", "core_kind")
    )


def classify_object_type(
    object_type: str | None,
    labels: Mapping[str, str] | None = None,
) -> Classification:
    """Resolve one provider label to a core kind, or report it unmapped.

    Resolution order is fixed and total: a core kind resolves to itself, a declared
    provider label to its declared kind, a legacy wire alias to its canonical kind,
    and a tenant label to the kind the tenant mapped it to. Nothing else resolves;
    in particular no value is coerced or defaulted.
    """

    value = str(object_type or "").strip()
    if not value:
        return Classification(kind=UNMAPPED, cause=CAUSE_UNMAPPED)
    if value in CORE_KINDS:
        return Classification(kind=value, cause=CAUSE_CORE_KIND)
    alias = WIRE_ALIASES.get(value)
    if alias is not None:
        return Classification(kind=alias, cause=CAUSE_WIRE_ALIAS)
    declared = PROVIDER_OBJECT_TYPES.get(value)
    if declared is not None:
        return Classification(kind=declared, cause=CAUSE_DECLARED)
    if labels:
        tenant = labels.get(value)
        if tenant is not None and tenant in CORE_KINDS:
            return Classification(kind=tenant, cause=CAUSE_TENANT_LABEL)
    return Classification(kind=UNMAPPED, cause=CAUSE_UNMAPPED)


def require_object_type(
    object_type: str | None,
    *,
    labels: Mapping[str, str] | None = None,
) -> str:
    """Return the core kind for a write, or refuse the value by name."""

    classification = classify_object_type(object_type, labels)
    if classification.unmapped:
        raise UnsupportedObjectType(
            str(object_type or ""),
            declared=declared_object_types(),
            tenant_labels=sorted(labels or ()),
        )
    return classification.kind


def classify_catalog_kind(
    kind: str | None,
    labels: Mapping[str, str] | None = None,
) -> Classification:
    """Classification for a catalog page kind, including the non-kind page roots.

    ``index`` is the Brain's own index page: it is a view of the library, not a
    content kind, so it is ``needs_home`` rather than an unmapped provider label.
    """

    value = str(kind or "").strip()
    if value in {"", "index"}:
        return Classification(kind=UNMAPPED, cause=CAUSE_NEEDS_HOME)
    return classify_object_type(value, labels)
