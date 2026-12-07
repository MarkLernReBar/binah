"""The citation shape, and the parser that reads an answer's citations back.

The round trip is the point: only an accepted page is citable, the page id lives in
the path so the next turn can read that exact page, and the parser has to find it
again from the printed text. A citation this surface can write but not read back
would break every follow-up.
"""

from __future__ import annotations

from knowledge_assistant.citations import (
    AssistantCitation,
    citation_for_page,
    citations_for_rows,
    cited_pages,
    page_path,
)


def _row(**overrides):
    row = {
        "id": "0f4c1a3e-1d1e-4f4a-9c1a-6c1f4d2b7a10",
        "slug": "icp",
        "title": "ICP",
        "page_type": "icp",
        "body": "Mid-market property managers, 200 to 2,000 units.",
        "as_of": "2026-11-01T00:00:00+00:00",
        "stale": False,
        "owner": "Ada Lovelace",
        "claims": [
            {
                "id": "claim-1",
                "text": "Mid-market property managers, 200 to 2,000 units.",
                "source_ref": "crm:account:42",
            }
        ],
    }
    row.update(overrides)
    return row


def test_a_page_becomes_one_citation_carrying_its_id_in_the_path():
    citation = citation_for_page(_row())

    assert citation.ref == "brain:0f4c1a3e-1d1e-4f4a-9c1a-6c1f4d2b7a10"
    assert citation.path == "/knowledge?page=brain:0f4c1a3e-1d1e-4f4a-9c1a-6c1f4d2b7a10"
    assert citation.citation == (
        "[accepted: ICP](/knowledge?page=brain:0f4c1a3e-1d1e-4f4a-9c1a-6c1f4d2b7a10)"
    )
    assert citation.claim_ids == ("claim-1",)
    assert citation.source_refs == ("crm:account:42",)


def test_the_snippet_quotes_the_first_claim_before_the_body():
    citation = citation_for_page(
        _row(body="A body that says something else.", claims=[{"id": "c", "text": "The claim.", "source_ref": "case:1"}])
    )

    assert citation.snippet == "The claim."


def test_a_long_claim_is_clipped_at_a_word_boundary_with_an_ellipsis():
    long_claim = "word " * 100
    citation = citation_for_page(_row(claims=[{"id": "c", "text": long_claim, "source_ref": "case:1"}]))

    assert citation.snippet.endswith("\u2026")
    assert len(citation.snippet) <= 241


def test_the_payload_declares_its_authority_as_accepted():
    payload = citation_for_page(_row()).as_payload()

    assert payload["authority"] == "accepted"
    assert payload["page_id"] == "0f4c1a3e-1d1e-4f4a-9c1a-6c1f4d2b7a10"
    assert payload["citation"].startswith("[accepted: ICP]")


def test_rows_become_one_citation_per_page_in_the_read_order():
    citations = citations_for_rows(
        [
            _row(),
            _row(id="1b2c3d4e-1d1e-4f4a-9c1a-6c1f4d2b7a10", slug="other", title="Other"),
            _row(),
        ]
    )

    assert [citation.slug for citation in citations] == ["icp", "other"]


def test_a_row_with_no_id_is_not_citable():
    assert citations_for_rows([_row(id="")]) == []


def test_a_printed_citation_parses_back_to_the_same_page():
    citation = citation_for_page(_row())

    parsed = cited_pages(f"ICP is mid-market. {citation.citation}")

    assert len(parsed) == 1
    assert parsed[0].page_id == citation.page_id
    assert parsed[0].path == citation.path
    assert parsed[0].citation == citation.citation


def test_a_repeated_citation_parses_once():
    citation = citation_for_page(_row())

    parsed = cited_pages(f"{citation.citation} and again {citation.citation}")

    assert len(parsed) == 1


def test_a_link_to_another_surface_is_not_a_brain_citation():
    answer = "Look at [the workspace](/command-center/knowledge?page=0f4c-1) and [elsewhere](/knowledge)"

    assert cited_pages(answer) == []


def test_the_citation_path_is_built_in_one_place():
    page_id = "0f4c1a3e-1d1e-4f4a-9c1a-6c1f4d2b7a10"

    assert page_path(page_id) == f"/knowledge?page=brain:{page_id}"


def test_a_title_with_brackets_prints_as_a_clean_link():
    citation = AssistantCitation(
        ref="brain:x",
        page_id="x",
        slug="s",
        title="Pricing [internal]",
        page_type="pricing",
        path="/knowledge?page=x",
        snippet="",
        as_of="",
        stale=False,
        owner="",
        claim_ids=(),
        source_refs=(),
    )

    assert citation.citation == "[accepted: Pricing internal](/knowledge?page=x)"


def test_mixed_claims_never_borrow_an_id_or_source_from_another_claim():
    citation = citation_for_page(_row(body="Retired rate 4.25%", claims=[
        {"id": "unsupported", "text": "4.25%"},
        {"text": "A source only", "source_ref": "orphan"},
        {"id": "active", "text": "2.75%", "source_ref": "signed:correction"},
    ])).as_payload()
    assert citation["snippet"] == "2.75%"
    assert citation["facts"] == [{"id": "active", "text": "2.75%", "source_ref": "signed:correction"}]
    assert citation["claim_ids"] == ["active"] and citation["source_refs"] == ["signed:correction"]


def test_body_only_is_an_openable_document_with_no_factual_quote():
    item = citation_for_page(_row(claims=[], body="4.25%")).as_payload()
    assert item["evidence_kind"] == "document"
    assert item["authority"] == "accepted" and item["path"] == page_path(item["page_id"])
    assert item["snippet"] == "" and item["facts"] == [] and item["source_refs"] == []
