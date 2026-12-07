"""Typed read interpretation and shape refusals for admitted claim families.

A per-field Research fact (``research_accepted_fact.v1``) carries no ``text``:
its meaning is the predicate (``field_key``), value, unit and pinned field
definition. The shared accepted-claim read path and the reflection window must
derive a statement from those typed fields -- never render a company display
name as if it were the assertion -- and an unsupported payload shape must be
refused at compilation, not stringified.
"""

from __future__ import annotations

import pytest

from organization_knowledge.fact_interpretation import (
    interpret_claim_payload,
    validate_claim_payload,
    validate_relationship_item,
)
from organization_knowledge.lifecycle import _accepted_claim_text
from organization_knowledge.services import KnowledgeServiceError


def fact_payload(**overrides):
    payload = {
        "schema_version": "research_accepted_fact.v1",
        "subject_type": "company",
        "subject_id": "mhnproperties.com",
        "field_key": "company_name",
        "value": "Acme",
        "value_type": "string",
        "unit": "",
        "field_contract": {"key": "company_name", "version": "v3"},
    }
    payload.update(overrides)
    return payload


def test_interpretation_exposes_subject_field_value_unit_and_definition():
    interpretation = interpret_claim_payload(
        fact_payload(), claim_type="research_context_fact"
    )
    assert interpretation is not None
    assert interpretation["subject_type"] == "company"
    assert interpretation["subject_id"] == "mhnproperties.com"
    assert interpretation["field_key"] == "company_name"
    assert interpretation["field_meaning"] == "Company name"
    assert interpretation["value"] == "Acme"
    assert interpretation["unit"] == ""
    assert interpretation["definition_key"] == "company_name"
    assert interpretation["definition_version"] == "v3"
    assert interpretation["statement"] == "Company name: Acme"


def test_named_fact_never_renders_the_company_display_name_as_the_assertion():
    text = _accepted_claim_text(fact_payload(), claim_type="research_context_fact")
    assert text == "Company name: Acme"
    assert text != "Acme"


def test_historical_unversioned_fact_still_interprets_without_schema_version():
    legacy = {
        "subject_type": "company",
        "subject_id": "mhnproperties.com",
        "field_key": "managed_units",
        "value": 580,
        "unit": "units",
    }
    interpretation = interpret_claim_payload(legacy, claim_type="research_context_fact")
    assert interpretation is not None
    assert interpretation["unversioned"] is True
    assert interpretation["statement"] == "Managed units: 580 units"


def test_legacy_fact_payload_without_text_feeds_the_shared_read_path():
    legacy = {
        "subject_type": "company",
        "subject_id": "mhnproperties.com",
        "field_key": "company_name",
        "value": "Acme",
    }
    assert (
        _accepted_claim_text(legacy, claim_type="research_context_fact")
        == "Company name: Acme"
    )


def test_validation_refuses_unsupported_schema_version():
    with pytest.raises(KnowledgeServiceError):
        validate_claim_payload(
            fact_payload(schema_version="research_accepted_fact.v2"),
            claim_type="research_context_fact",
        )


def test_validation_refuses_structured_value_instead_of_stringifying():
    with pytest.raises(KnowledgeServiceError):
        validate_claim_payload(
            fact_payload(value={"nested": True}), claim_type="research_context_fact"
        )


def test_validation_refuses_a_value_that_does_not_match_its_declared_type():
    with pytest.raises(KnowledgeServiceError):
        validate_claim_payload(
            fact_payload(value="false", value_type="boolean"),
            claim_type="research_context_fact",
        )
    with pytest.raises(KnowledgeServiceError):
        validate_claim_payload(
            fact_payload(value=True, value_type="integer"),
            claim_type="research_context_fact",
        )


def test_validation_leaves_an_unrelated_legacy_schema_id_alone():
    # An older producer's own relationship family keeps the historical
    # label-from-claim-type contract; only a drifted version of a registered
    # family is refused.
    validate_claim_payload(
        {
            "schema_version": "research_fact_link.v1",
            "text": "serves property type: Single-family",
            "subject_type": "company",
            "subject_id": "acme-0.com",
        },
        claim_type="research_context_fact",
    )


def test_validation_refuses_a_declared_fact_without_a_predicate():
    with pytest.raises(KnowledgeServiceError):
        validate_claim_payload(
            {"schema_version": "research_accepted_fact.v1", "value": "Acme"},
            claim_type="research_context_fact",
        )


def test_validation_leaves_an_unversioned_unrelated_shape_alone():
    # Historical and non-fact payloads under the claim type keep their
    # producer's contract; the family only claims declared shapes.
    validate_claim_payload(
        {"status": "gamma-state-marker", "flagged_claim": "unreviewed note"},
        claim_type="research_context_fact",
    )


def test_validation_accepts_the_registered_value_node_and_link_shapes():
    validate_claim_payload(
        {
            "schema_version": "research_value_node.v1",
            "subject_type": "software_product",
            "subject_id": "appfolio",
            "name": "AppFolio",
            "value": "AppFolio",
        },
        claim_type="research_context_fact",
    )
    validate_claim_payload(
        {
            "schema_version": "research_fact_links.v1",
            "subject_type": "company",
            "subject_id": "mhnproperties.com",
            "field_key": "software",
            "relationship_type": "uses",
            "value_node": {"target_kind": "software_product", "subject_ref": "appfolio"},
            "citations": [],
        },
        claim_type="research_context_fact",
    )


def test_relationship_validation_refuses_a_link_without_a_value_node():
    with pytest.raises(KnowledgeServiceError):
        validate_relationship_item(
            {
                "claim_type": "research_context_fact",
                "payload": {
                    "schema_version": "research_fact_links.v1",
                    "field_key": "software",
                    "relationship_type": "uses",
                },
            }
        )
