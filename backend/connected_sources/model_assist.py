"""Optional, per-source model assistance for one connected item's classification.

Why this is a separate module with an explicit consent flag rather than a default:

* **It costs money and it sends text out.** A connected feed is machine-driven and
  unattended, so a model call per item would be an unbounded paid job the operator
  never agreed to. ``SourceConnection.model_assisted`` is the operator's explicit
  opt-in, it is off by default, and a source without it never reaches this module.
* **It reuses the workspace's existing decision and extraction providers.** The
  category judgement is the same Jev call Add Knowledge already makes
  (``brain_suggest.choose_category`` via ``brain_suggest.suggest``'s
  ``organization_id``), and the sentence/title/folder draft is the same
  OpenAI-compatible completion (``brain_suggest.organization_completion``). No
  second model client and no second prompt live here.
* **Rules remain the fallback, and the fallback is visible.** The result carries
  an ``engine`` (``model`` or ``rules``) and a ``state`` naming WHY the model did
  not decide, which the connection stores and the API returns. "Classified by
  rules" and "the model is not configured" are different facts.
* **Private text is not sent.** ``brain_suggest.classify_scope`` is the product's
  existing test for "this reads as one person's own preference", and the review
  door refuses such material anyway. This module asks that question BEFORE any
  provider is called, so the text never leaves when the answer is private.
* **Only a grounded quote is persisted.** A model statement is used only if it is
  literally present in the item's own text
  (:func:`connected_sources.classification.grounded_statement`); otherwise the
  deterministic sentence from the source is kept.

Budget: the caller passes how many model calls this run may make. A synchronous
HTTP sync passes zero (a manual press must not sit through a batch of model
latencies: one 14 s completion per item is slower than the request budget), and
the scheduled pull passes a small bound. When the budget is spent the item is
classified by rules and marked ``budget`` — never silently, and never dropped.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from typing import Any, Callable

from organization_knowledge import brain_suggest

from .models import MODEL_STATES

logger = logging.getLogger(__name__)

#: Bounded lengths for what this module reports, so a model's text cannot become
#: a stored error message.
MAX_REASON_CHARS = 120

#: Model calls one scheduled run may make per connection. Small on purpose: each
#: call is a decision plus (often) a completion, and the scheduled pull is hourly.
MAX_MODEL_ITEMS_PER_SCHEDULED_RUN = 5

#: Model calls a synchronous, operator-triggered sync may make. Zero: see above.
MAX_MODEL_ITEMS_PER_INTERACTIVE_RUN = 0


@dataclass(frozen=True, slots=True)
class Budget:
    """How many model calls this run may still make."""

    remaining: int = 0

    def spend(self) -> "Budget":
        return Budget(remaining=max(0, self.remaining - 1))

    @property
    def available(self) -> bool:
        return self.remaining > 0


@dataclass(frozen=True, slots=True)
class Classification:
    """One item's classification: what decided it, and what it decided."""

    engine: str = "rules"
    state: str = "not_requested"
    reason: str = ""
    category: str = ""
    folder: str = ""
    title: str = ""
    statement: str = ""

    def __post_init__(self) -> None:
        if self.engine not in {"rules", "model"}:
            raise ValueError(f"unknown classification engine {self.engine!r}")
        if self.state not in MODEL_STATES:
            raise ValueError(f"unknown model state {self.state!r}")

    @property
    def used_model(self) -> bool:
        return self.engine == "model"


#: ``(completion, unavailable_reason)``, the shape ``organization_completion`` returns.
CompletionFactory = Callable[[], tuple[Callable[[str, str], str] | None, str]]

#: Replaced only by a test, exactly like ``providers.http.use_transport``. Production
#: leaves it unset and every call resolves the workspace's own provider.
_factory_override: CompletionFactory | None = None


@contextlib.contextmanager
def use_completion_factory(factory: CompletionFactory | None):
    """Replace the completion factory for the duration of a block. Tests only."""

    global _factory_override
    previous = _factory_override
    _factory_override = factory
    try:
        yield
    finally:
        _factory_override = previous


def _reason(text: object) -> str:
    return " ".join(str(text or "").split())[:MAX_REASON_CHARS]


def _rules(state: str, reason: str = "") -> Classification:
    return Classification(engine="rules", state=state, reason=_reason(reason))


def _completion_for(organization: Any) -> tuple[Callable[[str, str], str] | None, str]:
    """The workspace's own completion, exactly as Add Knowledge resolves it."""

    try:
        return brain_suggest.organization_completion(organization)
    except Exception as exc:  # noqa: BLE001 - a broken port is "unavailable", not a crash
        logger.warning("connected source completion port failed: %s", type(exc).__name__)
        return None, f"The workspace model could not be reached ({type(exc).__name__})."


def classify(
    *,
    organization: Any,
    text: str,
    title_hint: str = "",
    consented: bool,
    budget: Budget,
    completion_factory: CompletionFactory | None = None,
) -> tuple[Classification, Budget]:
    """Classify one item, and return the budget this call left.

    ``organization`` is the tenant row the providers are resolved from (it is not
    stored). ``consented`` is ``SourceConnection.model_assisted``; when it is
    false nothing is called and nothing is sent.
    """

    if not consented:
        return _rules("not_requested"), budget
    body = str(text or "")
    scope, scope_reason, ambiguous = brain_suggest.classify_scope(body[:2000])
    if scope == "personal" and not ambiguous:
        # Unshareable text does not leave this process. The review door would
        # refuse it too; not sending it is the difference that matters here.
        return _rules("refused_private", scope_reason), budget
    if not budget.available:
        return _rules("budget", "this run's model budget was already spent"), budget

    factory = completion_factory or _factory_override or (
        lambda: _completion_for(organization)
    )
    completion, unavailable_reason = factory()
    try:
        suggestion = brain_suggest.suggest(
            text=body,
            title_hint=title_hint,
            completion=completion,
            unavailable_reason=unavailable_reason,
            organization_id=str(getattr(organization, "id", "") or "") or None,
        )
    except Exception as exc:  # noqa: BLE001 - a suggestion failure must degrade to rules
        logger.warning("connected source model suggestion failed: %s", type(exc).__name__)
        return _rules("unavailable", f"the workspace model failed ({type(exc).__name__})"), budget

    spent = budget.spend()
    if suggestion.engine != "aria":
        # No extraction model answered. The shared Jev decision may still have
        # chosen the category, which is worth keeping — but the engine stays
        # "rules" and the state says the model was unavailable, because the
        # sentence written to review was selected by rules, not by a model.
        decision = suggestion.category_decision
        reason = suggestion.fallback_reason or "no model answered"
        category = folder = ""
        if decision is not None and decision.status == "suggested":
            category, folder = suggestion.category, suggestion.folder
            reason = f"{reason} The category came from the shared decision model."
        return (
            Classification(
                engine="rules",
                state="unavailable",
                reason=_reason(reason),
                category=category,
                folder=folder,
            ),
            spent,
        )

    statement = ""
    if suggestion.statement_source == "workspace_model":
        # Second, independent check: a quote only survives if the item contains it.
        statement = suggestion.statement
    reason = ""
    if not statement:
        reason = "the model did not select a verifiable source sentence"
    return (
        Classification(
            engine="model",
            state="used",
            reason=_reason(reason),
            category=suggestion.category,
            folder=suggestion.folder,
            title=suggestion.title,
            statement=statement,
        ),
        spent,
    )


__all__ = [
    "MAX_MODEL_ITEMS_PER_INTERACTIVE_RUN",
    "MAX_MODEL_ITEMS_PER_SCHEDULED_RUN",
    "Budget",
    "Classification",
    "CompletionFactory",
    "classify",
    "use_completion_factory",
]
