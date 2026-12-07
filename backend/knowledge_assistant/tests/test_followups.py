"""Follow-up classification and the two answers that start from a cited page by id.

The regression these encode is the one the source measured: a challenge to a sourced
answer must be answered from the page the answer cited, re-read by id, and must never
become a retraction because a new search found nothing. So the tests below check two
things at once: the reply quotes the cited page, and the reply never says the earlier
answer was wrong, unsupported or withdrawn.
"""

from __future__ import annotations

import pytest

from knowledge_assistant.citations import citation_for_page
from knowledge_assistant.followups import (
    CHALLENGE_FOLLOWUP_KIND,
    PROVENANCE_FOLLOWUP_KIND,
    answer_followup,
    challenge_answer,
    classify_brain_challenge,
    classify_brain_provenance_followup,
    followup_kind,
    plain_page_text,
    provenance_followup_answer,
)

PAGE_ID = "0f4c1a3e-1d1e-4f4a-9c1a-6c1f4d2b7a10"

PAGE = {
    "id": PAGE_ID,
    "slug": "competitors",
    "title": "Competitors",
    "page_type": "competitor",
    "body": "Buildium and AppFolio are the two competitors we meet most often.",
    "claims": [{"id": "c-1", "text": "Buildium is a competitor in property management.", "source_ref": "crm:account:42"}],
}

ANSWER = (
    "We meet two competitors most often. "
    + citation_for_page(PAGE).citation
)


def _read_page(page_id: str):
    return PAGE if page_id == PAGE_ID else None


@pytest.mark.parametrize(
    "text",
    [
        "this is wrong",
        "That's not right.",
        "No, Buildium is not a competitor.",
        "actually, that is incorrect",
        "the ICP is outdated",
    ],
)
def test_a_dispute_is_recognised(text):
    assert classify_brain_challenge(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "what is wrong with the sequence?",
        "Why is the competitor page long?",
        "",
        "Tell me the ICP",
        # Over the word limit: a long message is a new ask, not a dispute of the last one.
        "this is wrong " * 30,
    ],
)
def test_a_question_that_merely_holds_a_dispute_word_is_not_a_dispute(text):
    assert classify_brain_challenge(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "How did you get this?",
        "where did you find that",
        "what's the source for this?",
        "which brain page did you use",
        "who wrote that page?",
    ],
)
def test_a_provenance_question_is_recognised(text):
    assert classify_brain_provenance_followup(text) is True


@pytest.mark.parametrize("text", ["Tell me about pricing", "How do I import a list?", ""])
def test_anything_else_is_not_a_followup(text):
    assert followup_kind(text) == ""


def test_the_kinds_are_named():
    assert followup_kind("this is wrong") == CHALLENGE_FOLLOWUP_KIND
    assert followup_kind("how did you get this?") == PROVENANCE_FOLLOWUP_KIND


def test_a_challenge_quotes_the_cited_page_and_offers_a_correction_note():
    reply = challenge_answer("Actually, Buildium is not a competitor.", [ANSWER], _read_page)

    assert "The page my last answer used says" in reply
    assert "Buildium" in reply
    assert citation_for_page(PAGE).citation in reply
    assert "correction note" in reply
    assert "administrator" in reply


def test_a_challenge_never_retracts_the_earlier_answer():
    reply = challenge_answer("this is wrong", [ANSWER], _read_page).lower()

    for forbidden in ("i can't substantiate", "i cannot substantiate", "i was wrong", "retract"):
        assert forbidden not in reply


def test_a_challenge_with_no_cited_page_gets_no_reply():
    assert challenge_answer("this is wrong", ["No citations here."], _read_page) == ""


def test_a_challenge_survives_a_page_that_can_no_longer_be_opened():
    reply = challenge_answer("this is wrong", [ANSWER], lambda _page_id: None)

    assert "could not open it again" in reply
    assert "Nothing changes in the Brain" in reply


def test_a_dispute_names_the_operators_own_claim_when_it_carries_one():
    reply = challenge_answer(
        "No, Buildium is not a competitor we meet.", [ANSWER], _read_page
    )

    assert "You told me" in reply
    assert "Buildium is not a competitor we meet" in reply


def test_a_provenance_answer_states_owner_source_and_date_from_the_page():
    def read_provenance(_ref: str):
        return {"owner": "Ada Lovelace", "source": "crm:account:42", "saved_at": "2026-11-01T09:00:00Z"}

    reply = provenance_followup_answer(
        "How did you get this?", [ANSWER], _read_page, read_provenance
    )

    assert "My last answer came from" in reply
    assert "owner: Ada Lovelace" in reply
    assert "source: crm:account:42" in reply
    assert "saved: 2026-11-01" in reply


def test_a_provenance_answer_with_nothing_to_read_still_names_the_page():
    reply = provenance_followup_answer("How did you get this?", [ANSWER], lambda _id: None)

    assert citation_for_page(PAGE).citation in reply


def test_the_followup_entry_point_returns_kind_and_reply_together():
    kind, reply = answer_followup(
        user_text="that's not right", previous_answers=[ANSWER], read_page=_read_page
    )

    assert kind == CHALLENGE_FOLLOWUP_KIND
    assert "The page my last answer used says" in reply


def test_the_followup_entry_point_ignores_a_new_question():
    kind, reply = answer_followup(
        user_text="What is our pricing?", previous_answers=[ANSWER], read_page=_read_page
    )

    assert (kind, reply) == ("", "")


def test_page_prose_drops_headings_field_lines_and_repeats():
    text = "# Competitors\nBuildium is a competitor.\n- Buildium is a competitor.\n**Bold** claim."

    plain = plain_page_text(text)

    assert plain == "Buildium is a competitor. Bold claim."
