"""The read-budget classification and the search allowance.

These tests are the port's own contract. Each of the three states the source tells
apart has a case here, plus the case that must NOT match: a real policy denial and a
read that returned claims are both "not a budget stop", and treating either as one
would turn a refusal into a retry loop or a retry into a refused answer.
"""

from __future__ import annotations

import pytest

from knowledge_assistant.budget import (
    KnowledgeReadBudgetStop,
    knowledge_read_budget_stop,
    knowledge_read_spent_its_budget,
    knowledge_read_was_oversize,
    search_allowance,
)


def _denied(*, considered=3, included=0, excluded=None, anchors=None, missing=None):
    selection = {
        "considered_count": considered,
        "included_count": included,
        "excluded_count": len(excluded or []),
        "excluded": excluded or [],
    }
    if anchors is not None:
        selection["anchor_refs"] = anchors
    if missing is not None:
        selection["missing_required_sources"] = missing
    return {"status": "denied", "claims": [], "selection": selection}


def test_a_read_that_stopped_on_the_clock_is_a_time_stop():
    result = _denied(excluded=[{"reason": "context_budget_truncated"}], anchors=[])

    assert knowledge_read_budget_stop(result) is KnowledgeReadBudgetStop.TIME
    assert knowledge_read_spent_its_budget(result) is True
    assert knowledge_read_was_oversize(result) is False


def test_an_anchored_read_whose_exclusions_are_all_budget_cuts_stopped_on_size():
    result = _denied(
        excluded=[{"reason": "context_budget_truncated"}],
        anchors=[{"object_type": "account", "canonical_id": "a-1"}],
    )

    assert knowledge_read_budget_stop(result) is KnowledgeReadBudgetStop.SIZE
    assert knowledge_read_was_oversize(result) is True
    assert knowledge_read_spent_its_budget(result) is False


def test_a_policy_exclusion_among_budget_cuts_is_a_real_denial():
    result = _denied(
        excluded=[
            {"reason": "context_budget_truncated"},
            {"reason": "policy_denied"},
        ],
        anchors=[{"object_type": "account", "canonical_id": "a-1"}],
    )

    assert knowledge_read_budget_stop(result) is None


def test_a_denial_with_a_missing_required_source_is_not_a_budget_stop():
    result = _denied(
        excluded=[{"reason": "context_budget_truncated"}],
        anchors=[{"object_type": "account", "canonical_id": "a-1"}],
        missing=["profile_source:accounts"],
    )

    assert knowledge_read_budget_stop(result) is None


def test_an_excluded_count_that_does_not_match_the_reported_rows_is_not_a_budget_stop():
    result = _denied(excluded=[{"reason": "context_budget_truncated"}], anchors=[])
    result["selection"]["excluded_count"] = 2

    assert knowledge_read_budget_stop(result) is None


@pytest.mark.parametrize(
    "result",
    [
        {"status": "succeeded", "claims": []},
        {"status": "denied", "claims": [{"text": "something"}]},
        {"status": "denied", "selection": {"considered_count": 3, "included_count": 1}},
        {"status": "denied", "selection": None},
        {"status": "denied"},
        None,
        "not a mapping",
    ],
)
def test_anything_that_is_not_a_denied_empty_budget_read_is_not_classified(result):
    assert knowledge_read_budget_stop(result) is None


def test_the_allowance_counts_down_and_stops_at_zero():
    spent = search_allowance(limit=4, used=4)

    assert spent.allowed is False
    assert spent.remaining == 0
    assert search_allowance(limit=4, used=2).remaining == 2


def test_the_allowance_never_reports_a_negative_remainder():
    over = search_allowance(limit=4, used=9)

    assert over.remaining == 0
    assert over.allowed is False
