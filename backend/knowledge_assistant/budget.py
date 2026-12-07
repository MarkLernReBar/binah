"""Tell a knowledge read that ran out of time or room apart from a read that was refused.

Ported from ``ai_agents/knowledge_read_budget.py``. The reasoning is the source's
and it is kept verbatim in substance, because the classification is the point of
the module and re-deriving it here would be a second, subtly different rule.

The knowledge service labels a read that stops on a budget before it keeps one
claim ``denied``. That label is shared with a real policy refusal. Consumers need
the three apart: a slow read is a state to retry and to record, a read cut on
size is a state to record but not to retry, and a refusal is a state that stays
closed.

Two budgets stop a read this way (``organization_knowledge/lifecycle.py``,
``operational_context``):

* TIME: the clock check at the top of the candidate loop runs out before the
  first candidate is judged. No record is selected, so no record is excluded.
* SIZE: the include loop stops at the first selected claim because that claim
  alone is larger than ``max_context_tokens``; the closing loop then excludes
  every selected record as ``context_budget_truncated``. The order is fixed, so
  another read stops at the same claim.

The include loop has one clock check too, for entity expansion, and that runs
only on reads without anchors. So an anchored read whose excluded records are
all budget cuts stopped on SIZE, and an unanchored one cannot be told apart from
the result alone: it keeps the TIME treatment it had before this rule existed.

Beside that classification this module carries the assistant's own search
budget. A conversation may search a bounded number of times; the allowance is
spent from the append-only receipt log rather than from a second counter, so the
number a refusal quotes and the number an audit can count are the same number.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

#: A read that spends its latency budget before it judges one claim is a slow
#: read, not a refusal. It is read again under a new request id, so the first
#: stored result is not replayed. Two more reads with a short wait between them:
#: a loaded host usually recovers within seconds, and a third try adds load
#: without hope.
KNOWLEDGE_SLOW_READ_RETRIES = 2
KNOWLEDGE_SLOW_READ_BACKOFF_SECONDS = 2.0
KNOWLEDGE_SLOW_READ_REQUEST_SUFFIX = ":slow-read-"
#: Reason code a context pack reports for a required source whose read ran out of time.
KNOWLEDGE_READ_SLOW_REASON = "context_source_slow"
#: ``ContextPackSource.status`` of a required source whose read ran out of time.
KNOWLEDGE_READ_SLOW_STATUS = "timed_out"
#: Reason code a context pack reports for a required source whose read stopped at
#: a first claim larger than its context-token budget.
KNOWLEDGE_READ_OVERSIZE_REASON = "context_source_oversize"
#: ``ContextPackSource.status`` of a source whose read stopped at an oversize first claim.
KNOWLEDGE_READ_OVERSIZE_STATUS = "oversize"

#: Searches one conversation may take. Same number as the source's
#: ``MAX_FINDER_CALLS_PER_RUN``, because it is the same allowance: the source counts
#: ``find_in_brain`` calls per run, and this surface offers the same reader two ways
#: to spend one search (the deterministic accepted-page read and the optional
#: finder). Two separate counters of four would hand a conversation eight searches
#: and let a refusal on one route be evaded on the other, so both routes count the
#: same receipts against this one limit.
MAX_SEARCH_CALLS_PER_CONVERSATION = 4
#: The receipt kinds that spend the search allowance above. ``kind="answer"`` is a
#: grounded accepted-page read; ``kind="finder"`` is one governed finder call.
SEARCH_KINDS = ("answer", "finder")
#: Proposals one conversation may submit (source: ``MAX_TEACH_CALLS_PER_RUN``).
MAX_PROPOSALS_PER_CONVERSATION = 3

SEARCH_BUDGET_EXHAUSTED = "search_budget_exhausted"
PROPOSAL_BUDGET_EXHAUSTED = "proposal_budget_exhausted"


class KnowledgeReadBudgetStop(str, Enum):
    """The budget that stopped a ``denied`` knowledge read before it kept one claim."""

    TIME = "time"
    SIZE = "size"


def knowledge_read_budget_stop(result: Mapping[str, Any]) -> KnowledgeReadBudgetStop | None:
    """Which budget stopped a ``denied`` read, or ``None`` for any other result.

    Real policy denials leave a trace this check refuses to match: a missing
    required profile source, or a candidate excluded for a policy reason. The only
    exclusion a budget stop makes is ``context_budget_truncated``, so a read with
    candidates in scope, none included, no missing source and only budget
    exclusions stopped on a budget. One policy exclusion among them makes it a
    real denial. The module docstring says how TIME and SIZE are told apart.
    """

    if not isinstance(result, Mapping):
        return None
    if str(result.get("status") or "") != "denied" or result.get("claims"):
        return None
    selection = result.get("selection")
    if not isinstance(selection, Mapping):
        return None
    raw_excluded = selection.get("excluded")
    excluded = (
        [row for row in raw_excluded if isinstance(row, Mapping)]
        if isinstance(raw_excluded, list)
        else []
    )
    only_budget_exclusions = int(selection.get("excluded_count") or 0) == len(excluded) and all(
        row.get("reason") == "context_budget_truncated" for row in excluded
    )
    if not (
        int(selection.get("considered_count") or 0) > 0
        and int(selection.get("included_count") or 0) == 0
        and not selection.get("missing_required_sources")
        and only_budget_exclusions
    ):
        return None
    if excluded and selection.get("anchor_refs"):
        return KnowledgeReadBudgetStop.SIZE
    return KnowledgeReadBudgetStop.TIME


def knowledge_read_spent_its_budget(result: Mapping[str, Any]) -> bool:
    """True when a ``denied`` read stopped on time, before it judged any claim."""

    return knowledge_read_budget_stop(result) is KnowledgeReadBudgetStop.TIME


def knowledge_read_was_oversize(result: Mapping[str, Any]) -> bool:
    """True when a ``denied`` read stopped at a first claim larger than its token budget."""

    return knowledge_read_budget_stop(result) is KnowledgeReadBudgetStop.SIZE


@dataclass(frozen=True)
class SearchAllowance:
    """How many searches a conversation has left, and the refusal when it has none."""

    limit: int
    used: int

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    @property
    def allowed(self) -> bool:
        return self.used < self.limit

    def as_payload(self) -> dict[str, int | bool]:
        return {"limit": self.limit, "used": self.used, "remaining": self.remaining}


def search_allowance(*, limit: int, used: int) -> SearchAllowance:
    """The allowance for one conversation; the caller counts ``used`` from receipts."""

    return SearchAllowance(limit=max(0, int(limit)), used=max(0, int(used)))


__all__ = [
    "KNOWLEDGE_READ_OVERSIZE_REASON",
    "KNOWLEDGE_READ_OVERSIZE_STATUS",
    "KNOWLEDGE_READ_SLOW_REASON",
    "KNOWLEDGE_READ_SLOW_STATUS",
    "KNOWLEDGE_SLOW_READ_BACKOFF_SECONDS",
    "KNOWLEDGE_SLOW_READ_REQUEST_SUFFIX",
    "KNOWLEDGE_SLOW_READ_RETRIES",
    "MAX_PROPOSALS_PER_CONVERSATION",
    "MAX_SEARCH_CALLS_PER_CONVERSATION",
    "PROPOSAL_BUDGET_EXHAUSTED",
    "SEARCH_BUDGET_EXHAUSTED",
    "SEARCH_KINDS",
    "KnowledgeReadBudgetStop",
    "SearchAllowance",
    "knowledge_read_budget_stop",
    "knowledge_read_spent_its_budget",
    "knowledge_read_was_oversize",
    "search_allowance",
]
