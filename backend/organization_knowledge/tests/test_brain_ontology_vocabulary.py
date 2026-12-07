"""Brain ontology vocabulary: roles, predicates, kind aliases, and the no-client-names rule.

Slice A leaves the wire alone: ``BusinessType`` and ``classify_catalog_kind`` keep their
output. Slice G keeps tenant words out of code: a name that belongs to one customer must
come from that tenant's data.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from organization_knowledge import brain_ontology as ontology
from organization_knowledge import object_types
from organization_knowledge.wiki_catalog_contracts import BusinessType
from typing import get_args

PACKAGE = Path(__file__).resolve().parents[1]


def test_role_vocabulary_is_the_declared_nine():
    assert object_types.ROLES == (
        "self",
        "customer",
        "prospect",
        "competitor",
        "partner",
        "vendor",
        "investor",
        "other",
        "unknown",
    )


def test_account_and_company_resolve_to_organization_and_outcome_to_event():
    assert object_types.ontology_kind("account") == "organization"
    assert object_types.ontology_kind("company") == "organization"
    assert object_types.ontology_kind("outcome") == "event"
    # Every other value is itself; nothing is invented.
    assert object_types.ontology_kind("person") == "person"
    assert object_types.ontology_kind("") == ""
    assert dict(object_types.KIND_ALIASES) == {
        "account": "organization",
        "company": "organization",
        "outcome": "event",
    }


@pytest.mark.parametrize(
    "value, kind",
    [
        ("account", "account"),
        ("company", "account"),
        ("person", "person"),
        ("outcome", "outcome"),
        ("segment", "segment"),
        ("fact", "fact"),
        ("play", "play"),
        ("source", "source"),
        ("agent", "agent"),
        ("concept", "concept"),
    ],
)
def test_classify_catalog_kind_output_is_unchanged(value, kind):
    assert object_types.classify_catalog_kind(value).kind == kind


def test_the_wire_taxonomy_gains_no_new_kind():
    assert set(get_args(BusinessType)) == {
        "company",
        "account",
        "person",
        "segment",
        "concept",
        "fact",
        "play",
        "brief",
        "outcome",
        "source",
        "agent",
        "unclassified",
    }
    assert "organization" not in get_args(BusinessType)
    assert "event" not in get_args(BusinessType)


def test_a_role_entry_is_validated_and_normalised():
    entry = ontology.normalize_role_entry(
        {"role": "competitor", "status": "accepted", "source_ref": " x ", "valid_from": "2026-01-01"}
    )
    assert entry == {
        "role": "competitor",
        "valid_from": "2026-01-01",
        "valid_to": None,
        "source_ref": "x",
        "status": "accepted",
    }
    assert ontology.normalize_roles(None) is None
    assert ontology.normalize_roles([]) == []
    with pytest.raises(ontology.OntologyError, match="unknown role"):
        ontology.normalize_role_entry({"role": "rival", "status": "accepted"})
    with pytest.raises(ontology.OntologyError, match="status"):
        ontology.normalize_role_entry({"role": "customer", "status": "maybe"})
    with pytest.raises(ontology.OntologyError, match="unknown fields"):
        ontology.normalize_role_entry({"role": "customer", "status": "accepted", "x": 1})
    with pytest.raises(ontology.OntologyError, match="before"):
        ontology.normalize_role_entry(
            {"role": "customer", "status": "accepted", "valid_from": "2026-02-01", "valid_to": "2026-01-01"}
        )
    # A tenant role in its own namespace is allowed.
    assert ontology.normalize_role_entry({"role": "tenant:franchisee", "status": "proposed"})


def test_only_an_accepted_current_role_counts():
    entries = [
        {"role": "competitor", "status": "accepted", "valid_to": None},
        {"role": "customer", "status": "proposed"},
        {"role": "unknown", "status": "accepted"},
        {"role": "partner", "status": "accepted", "valid_to": "2020-01-01"},
        {"role": "vendor", "status": "accepted", "valid_from": "2999-01-01"},
    ]
    assert ontology.accepted_roles(entries) == ["competitor"]
    assert ontology.accepted_roles(None) == []


def test_predicates_are_the_core_list_and_tenant_ones_need_a_core_parent():
    assert len(ontology.CORE_PREDICATES) == 19
    assert ontology.resolve_predicate("competes_with") == ("competes_with", None)
    assert ontology.resolve_predicate("tenant:franchises", "part_of") == (
        "part_of",
        "tenant:franchises",
    )
    with pytest.raises(ontology.OntologyError, match="core parent"):
        ontology.resolve_predicate("tenant:franchises")
    with pytest.raises(ontology.OntologyError, match="core parent"):
        ontology.resolve_predicate("tenant:franchises", "not_core")
    with pytest.raises(ontology.OntologyError, match="unknown predicate"):
        ontology.resolve_predicate("rivals")
    with pytest.raises(ontology.OntologyError, match="takes no parent"):
        ontology.resolve_predicate("uses", "offers")


# Tenant words. A list of names in code is the defect this test guards against, so the
# list lives in this test, which is the only place allowed to hold them.
_TENANT_WORDS = (
    "appfolio",
    "buildium",
    "yardi",
    "acme_erp",
    "northwind_ops",
    "contoso_cloud",
    "propertyware",
    "realpage",
    "entrata",
    "rent manager",
)


def _non_test_python() -> list[Path]:
    return sorted(
        path
        for path in PACKAGE.rglob("*.py")
        if "tests" not in path.relative_to(PACKAGE).parts
        and "__pycache__" not in path.parts
    )


def test_no_client_name_appears_in_non_test_organization_knowledge_code():
    pattern = re.compile("|".join(re.escape(word) for word in _TENANT_WORDS), re.IGNORECASE)
    offenders = [
        f"{path.relative_to(PACKAGE)}:{number}"
        for path in _non_test_python()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]
    assert not offenders, (
        "client names belong in tenant data (a page alias or a role), not in code: "
        + ", ".join(offenders)
    )


def test_the_search_synonym_table_holds_no_tenant_word():
    from organization_knowledge import brain_reads

    words = {extra for _trigger, extras in brain_reads._SEARCH_SYNONYMS for extra in extras}
    assert not words & set(_TENANT_WORDS)
    assert "competitor" not in {trigger for trigger, _ in brain_reads._SEARCH_SYNONYMS}
