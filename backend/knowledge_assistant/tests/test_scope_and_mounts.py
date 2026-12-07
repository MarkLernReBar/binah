"""The Context Profile lens refusal and the tool mount table.

The lens truth table is the source's, case for case: a lens admits native pages only
when it inherits unscoped pages, restricts nothing, weights nothing non-positively
and returns partial conflicts. Every other lens refuses, and the refusal never
silently widens to the whole Brain.

The mount table keeps the source's refusal ORDER, because a surface that shows the
reason must show the one that actually applies: unauthenticated first, then an
unmounted turn, then a grounded turn, then the builder surface.
"""

from __future__ import annotations

import pytest

from knowledge_assistant.mounts import (
    REASON_BUILDER_SURFACE,
    REASON_KNOWLEDGE_GROUNDED,
    REASON_MOUNTED,
    REASON_NOT_MOUNTED,
    REASON_UNAUTHENTICATED,
    TOOL_FIND_IN_BRAIN,
    TOOL_PROPOSE_BRAIN_KNOWLEDGE,
    TOOL_READ_PAGE_BY_ID,
    TOOL_SEARCH,
    assistant_mounts,
)
from knowledge_assistant.scope import native_pages_lens_refusal

OPEN_LENS = {
    "selection_lens": {
        "dimensions": {"inherit_unscoped": True},
        "sources": {},
        "conflicts": {"on_unresolved": "return_partial"},
    }
}


def test_an_unrestricted_lens_admits_native_pages():
    assert native_pages_lens_refusal(OPEN_LENS) is None


def test_a_turn_with_no_lens_is_refused_rather_than_widened():
    assert native_pages_lens_refusal({}) == "not searched: profile lens unavailable"


@pytest.mark.parametrize(
    "lens",
    [
        # does not inherit unscoped pages
        {"dimensions": {}, "sources": {}, "conflicts": {"on_unresolved": "return_partial"}},
        # includes a dimension
        {
            "dimensions": {"inherit_unscoped": True, "include": ["industry"]},
            "sources": {},
            "conflicts": {"on_unresolved": "return_partial"},
        },
        # excludes a dimension
        {
            "dimensions": {"inherit_unscoped": True, "exclude": ["segment"]},
            "sources": {},
            "conflicts": {"on_unresolved": "return_partial"},
        },
        # restricts a source list
        {
            "dimensions": {"inherit_unscoped": True},
            "sources": {"required": ["crm"]},
            "conflicts": {"on_unresolved": "return_partial"},
        },
        # weights a source at zero
        {
            "dimensions": {"inherit_unscoped": True},
            "sources": {"weights": {"crm": 0}},
            "conflicts": {"on_unresolved": "return_partial"},
        },
        # refuses to return partial conflicts
        {
            "dimensions": {"inherit_unscoped": True},
            "sources": {},
            "conflicts": {"on_unresolved": "refuse"},
        },
        # invalidates a source on the binding, not the lens
        {
            "selection_lens": {
                "dimensions": {"inherit_unscoped": True},
                "sources": {},
                "conflicts": {"on_unresolved": "return_partial"},
            },
            "source_weights": {"crm": -1},
        },
    ],
)
def test_a_restricting_lens_refuses_with_one_reason(lens):
    if "selection_lens" not in lens:
        lens = {"selection_lens": lens}

    assert native_pages_lens_refusal(lens) == "not searched: restricted Context Profile"


def test_an_authenticated_mounted_turn_gets_every_tool():
    mounts = assistant_mounts(authenticated=True, wiki_mounted=True)

    assert mounts.decision(TOOL_SEARCH).admitted is True
    assert {decision.tool for decision in mounts.admitted} == {
        TOOL_SEARCH,
        TOOL_READ_PAGE_BY_ID,
        TOOL_FIND_IN_BRAIN,
        TOOL_PROPOSE_BRAIN_KNOWLEDGE,
    }
    assert mounts.decision(TOOL_SEARCH).reason == REASON_MOUNTED


def test_an_unauthenticated_caller_is_refused_first():
    mounts = assistant_mounts(authenticated=False, wiki_mounted=False, knowledge_grounded=True)

    assert mounts.admitted == ()
    assert mounts.decision(TOOL_SEARCH).reason == REASON_UNAUTHENTICATED


def test_a_turn_without_the_mount_is_refused():
    mounts = assistant_mounts(authenticated=True, wiki_mounted=False)

    assert mounts.decision(TOOL_FIND_IN_BRAIN).reason == REASON_NOT_MOUNTED


def test_a_grounded_turn_gets_no_search_tool():
    mounts = assistant_mounts(authenticated=True, wiki_mounted=True, knowledge_grounded=True)

    assert mounts.decision(TOOL_SEARCH).reason == REASON_KNOWLEDGE_GROUNDED


def test_a_builder_turn_gets_no_broad_route():
    mounts = assistant_mounts(
        authenticated=True, wiki_mounted=True, sequence_builder_surface=True
    )

    assert mounts.decision(TOOL_PROPOSE_BRAIN_KNOWLEDGE).reason == REASON_BUILDER_SURFACE


def test_the_payload_names_every_tool_and_why():
    payload = assistant_mounts(authenticated=True, wiki_mounted=False).as_payload()

    assert payload["admitted"] == []
    assert payload["tools"][TOOL_SEARCH]["reason"] == REASON_NOT_MOUNTED
