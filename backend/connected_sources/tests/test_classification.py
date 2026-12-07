"""Classification: identity belongs to the connection, and quotes must be grounded.

No database is touched here: these are the two properties every persisted claim
and page depends on.
"""

from __future__ import annotations

import uuid

import pytest

from connected_sources import classification
from connected_sources.integration import SourceMaterial
from connected_sources.tests.support import utc
from organization_knowledge.business_pages import PAGE_TYPE_KEYS
from organization_knowledge.brain_external_ingest import ExternalSignalInput

CONNECTION_A = str(uuid.uuid4())
CONNECTION_B = str(uuid.uuid4())


def material(text="Deal: Acme renewal closed won. Amount: 12000.", external_id="987"):
    return SourceMaterial(
        external_id=external_id,
        title="Deal 987",
        text=text,
        url="https://app.hubspot.com/contacts/12345/record/0-3/987",
        changed_at=utc(2026, 1, 5, 10, 0),
    )


def test_two_connections_with_the_same_provider_id_get_different_references():
    first = classification.source_ref_for(CONNECTION_A, "hubspot", "987", "abc")
    second = classification.source_ref_for(CONNECTION_B, "hubspot", "987", "abc")

    assert first != second
    assert CONNECTION_A in first and CONNECTION_B in second
    # Identical content from two connections must not collapse onto one claim.
    assert first.split(":")[:2] != second.split(":")[:2]


def test_a_long_identifier_is_hashed_deterministically_and_stays_unique():
    long_id = "x" * 900
    other_long = "x" * 899 + "y"
    first = classification.source_ref_base(CONNECTION_A, "github", long_id)
    again = classification.source_ref_base(CONNECTION_A, "github", long_id)
    other = classification.source_ref_base(CONNECTION_A, "github", other_long)

    assert first == again
    assert first != other
    assert len(first) <= classification.MAX_SOURCE_REF_CHARS
    versioned = classification.source_ref_for(CONNECTION_A, "github", long_id, "c" * 64)
    assert len(versioned) <= classification.MAX_SOURCE_REF_CHARS


def test_a_reference_without_a_connection_is_refused():
    with pytest.raises(ValueError):
        classification.source_ref_base("", "slack", "C0123:1767609900.000200")


def test_every_provider_payload_is_accepted_by_the_review_door():
    for provider in ("slack", "hubspot", "github", "unknown-provider"):
        payload = classification.build_signal_payload(
            connection_id=CONNECTION_A,
            provider=provider,
            label="label",
            material=material(),
            source_ref=classification.source_ref_for(CONNECTION_A, provider, "987", "abc"),
        )
        # The door's own model, plus the catalog's page-type rule.
        signal = ExternalSignalInput.model_validate(payload)
        assert signal.page_type in PAGE_TYPE_KEYS, (provider, signal.page_type)
        assert signal.category in classification.CATEGORY_VALUES
        assert CONNECTION_A in payload["body"]


def test_grounded_statement_requires_a_literal_quote():
    text = "Deal: Acme renewal closed won.\n\nAmount: 12000."
    assert classification.grounded_statement(text, "Acme renewal closed won") == (
        "Acme renewal closed won"
    )
    assert classification.grounded_statement(text, "Acme renewal was won") == ""
    assert classification.grounded_statement(text, "") == ""


def test_a_suggestion_only_replaces_what_it_can_ground():
    class Suggestion:
        engine = "model"
        state = "used"
        category = "products"
        folder = "pricing"
        title = "Pricing decision"
        statement = "Acme renewal closed won"

    payload = classification.build_signal_payload(
        connection_id=CONNECTION_A,
        provider="hubspot",
        label="label",
        material=material(),
        source_ref="connected-source:x",
        suggestion=Suggestion(),
    )
    assert payload["category"] == "products"
    assert payload["folder"] == "pricing"
    assert payload["statement"] == "Acme renewal closed won"

    Suggestion.statement = "Something the source never says"
    payload = classification.build_signal_payload(
        connection_id=CONNECTION_A,
        provider="hubspot",
        label="label",
        material=material(),
        source_ref="connected-source:x",
        suggestion=Suggestion(),
    )
    assert payload["statement"].startswith("Deal: Acme renewal closed won")
