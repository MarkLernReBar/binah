"""Typed approval-card summaries, per (capability key, operation).

An approval card has to say what the reviewer is approving. The default card is
the capability contract's own text -- correct, and generic: "Approve this account
change?" tells a reviewer nothing about WHICH suggestion or WHICH note. This
module turns a validated request into the few lines that answer that, and the
caller merges them over the contract's generic copy.

WHAT IS HERE, AND WHAT IS NOT
-----------------------------

Two capabilities can reach a review-first card in this product:

* ``organization_knowledge.maintenance_decision.write`` -- accept, reject,
  retract or defer one suggested Brain clean-up;
* ``organization_knowledge.brain_note.write`` -- file one remembered note as a
  proposed page.

Both build their card from the REQUEST ALONE. That is a deliberate narrowing of
the source tree's design, which read the target through each owning surface's
public reader (lane detail, enrollment runtime, the approval queue) so the card
could describe live state. Those readers belong to surfaces this product does not
ship; keeping the call sites would be describing rows that do not exist. A
request-only card also cannot fail a write for a read: there is no reader to be
down, no scope to bind, and no second transaction while a card is built.

A target the request cannot name yields ``None``, and the caller keeps the
generic summary. A tenancy refusal is never swallowed here because there is no
tenancy read here at all.

COPY RULES THE CALLER RELIES ON
-------------------------------

``outcome`` is ONE sentence ending in ``.``, at most ``OUTCOME_LIMIT`` characters,
with no ``?``, ``<`` or ``>``: the platform turns it into the card's question by
replacing the final period. User-authored text (a reason, a note title) goes in
``changes``, which the caller bounds per line and per list.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

OUTCOME_LIMIT = 200

MAINTENANCE_DECISION_WRITE = "organization_knowledge.maintenance_decision.write"
BRAIN_NOTE_WRITE = "organization_knowledge.brain_note.write"

#: The operation label a whole-action capability reports when its request names
#: none. Both capabilities above are one action with no dispatch subcommand.
WHOLE_ACTION_OPERATION = ""


class ProposalChangesNothing(ValueError):
    """A request that cannot produce a card because it asks for no change."""


def _text(value: Any) -> str:
    return str(value or "").strip()


def _bounded(sentence: str) -> str:
    """One sentence, ending in ``.``, within the card's limit and character set."""

    cleaned = " ".join(sentence.replace("<", "").replace(">", "").replace("?", "").split())
    if not cleaned:
        return ""
    if not cleaned.endswith("."):
        cleaned = f"{cleaned}."
    if len(cleaned) <= OUTCOME_LIMIT:
        return cleaned
    # Shorten the SUBJECT, never the sentence end: a truncated sentence would lose
    # the period the caller replaces with a question mark.
    head = cleaned[: OUTCOME_LIMIT - 1].rstrip(" ,;:-")
    return f"{head}…."


def _ref_label(value: Any) -> str:
    """The human-readable part of a ``clean_up:<kind>:<date>:<hash>`` reference."""

    raw = _text(value)
    parts = raw.split(":")
    if len(parts) >= 2 and parts[0] == "clean_up":
        return parts[1].replace("_", " ")
    return raw


_DECISION_LABELS = {
    "accept": "Accept",
    "reject": "Reject",
    "retract": "Retract",
    "defer": "Defer",
}

_DECISION_CONSEQUENCES = {
    "accept": "Accepting closes the suggestion once its effect is proven.",
    "reject": "Dismissing closes the suggestion without changing accepted knowledge.",
    "retract": "Retracting withdraws the suggestion and records why.",
    "defer": "Deferring keeps the suggestion open for a later decision.",
}


def _maintenance_decision_summary(
    *, organization: Any, actor: Any, request: Mapping[str, Any], operation: str
) -> Mapping[str, Any]:
    item_ref = _text(request.get("item_ref"))
    decision = _text(request.get("decision"))
    reason = _text(request.get("reason"))
    if not item_ref or not decision:
        raise ProposalChangesNothing("a maintenance decision needs a suggestion and a decision")
    label = _DECISION_LABELS.get(decision, decision.title())
    subject = _ref_label(item_ref)
    lines = [_DECISION_CONSEQUENCES.get(decision, "")]
    if reason:
        lines.append(f"Reason: {reason}")
    return {
        "outcome": _bounded(f"{label} the suggested {subject} clean-up"),
        "changes": [line for line in lines if line],
    }


def _brain_note_summary(
    *, organization: Any, actor: Any, request: Mapping[str, Any], operation: str
) -> Mapping[str, Any]:
    title = _text(request.get("title"))
    body = _text(request.get("text"))
    if not title or not body:
        raise ProposalChangesNothing("a remembered note needs a title and text")
    lines = [f"Title: {title}", f"Text: {body}"]
    category = _text(request.get("category"))
    if category:
        lines.append(f"Category: {category}")
    return {
        "outcome": _bounded(f"File the remembered note “{title}” as a proposed page"),
        "changes": lines,
    }


_BUILDERS: dict[str, Callable[..., Mapping[str, Any]]] = {
    MAINTENANCE_DECISION_WRITE: _maintenance_decision_summary,
    BRAIN_NOTE_WRITE: _brain_note_summary,
}

#: Per capability: operation -> (slot kind, the request fields naming the target).
#: A newer proposal whose slot equals a pending episode's slot (same
#: organization, principal and action key) replaces it. The slot deliberately
#: leaves out the operation, so a newer ask on the same target replaces the older
#: one. Operations not listed have no slot and never supersede.
SUPERSEDE_SLOT_RULES: dict[str, dict[str, tuple[str, tuple[str, ...]]]] = {
    MAINTENANCE_DECISION_WRITE: {
        decision: ("suggestion", ("item_ref",))
        for decision in ("accept", "reject", "retract", "defer")
    },
}


def has_typed_approval_summary(action_key: str, operation: str) -> bool:
    return str(action_key or "") in _BUILDERS


def build_typed_approval_summary(
    *,
    action_key: str,
    request: Mapping[str, Any],
    organization: Any,
    actor: Any,
) -> Mapping[str, Any] | None:
    """Typed summary for one validated request, or ``None`` for the generic one."""

    if organization is None or actor is None or not isinstance(request, Mapping):
        return None
    builder = _BUILDERS.get(str(action_key or ""))
    if builder is None:
        return None
    summary = builder(
        organization=organization,
        actor=actor,
        request=request,
        operation=_text(request.get("operation")),
    )
    if not isinstance(summary, Mapping) or not summary.get("outcome"):
        raise ProposalChangesNothing("the summary builder produced no card line")
    return summary


def approval_supersede_slot(action_key: Any, request: Any) -> str | None:
    """The supersede slot ``"<action_key>|<kind>:<target>"``, or ``None``.

    Computed from the immutable capability request alone. A missing target means
    no slot, so a malformed request never replaces another episode.
    """

    if not isinstance(request, Mapping):
        return None
    rules = SUPERSEDE_SLOT_RULES.get(str(action_key or ""))
    if not rules:
        return None
    rule = rules.get(_text(request.get("operation")) or _text(request.get("decision")))
    if rule is None:
        return None
    kind, fields = rule
    values = [_text(request.get(field)) for field in fields]
    if not all(values):
        return None
    return f"{action_key}|{kind}:{':'.join(values)}"
