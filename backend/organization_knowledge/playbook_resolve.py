"""Deterministic slot resolution for governed playbooks (PRD C1/C2).

``resolve_playbook_slots`` resolves every declared slot of one playbook
revision from its declared source-role bindings. A bound slot resolves ONLY
from its own ``source_ref`` + ``selector`` — never inferred across sources
(C1). A missing or ambiguous source field raises ``SlotSourceGap`` carrying
the exact gap text (C2), and nothing is guessed into final copy. The only
default ever applied is an operator-authored ``default_rule`` on an UNBOUND
slot; a bound slot with a gap fails loud even when a default exists.

Gap texts are part of the contract and pinned by tests::

    "<source_ref> is not available"                     source not in sources
    "<source_ref> has no <selector>"                    selector missing/blank
    "<source_ref> has an ambiguous <selector>"          selector crosses a list
    "<source_ref> value at <selector> is not a <type>"   wrong slot_type shape
    "<source_ref> has no as_of for the freshness bound"  freshness unprovable
    "<source_ref> is stale for slot <slot> (as of <obs> is before the required <bound>)"
    "<slot> is required and has neither a source binding nor an operator default"
    "<slot> is bound more than once; declare exactly one source per slot"
    "<slot> is bound but not declared as a playbook slot"
    "<slot> operator default is not a <type>"
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone as dt_timezone
from typing import Any, Iterable, Mapping

from .playbook import PlaybookSlot, normalize_slot_key


class SlotSourceGap(Exception):
    """A declared slot could not be resolved from its declared source.

    Fail loud, never default silently (except an operator-authored
    ``default_rule`` on an unbound slot). ``reason`` IS the exact gap text.
    """

    def __init__(self, slot_key: str, source_ref: str, reason: str):
        self.slot_key = slot_key
        self.source_ref = source_ref
        self.reason = reason
        super().__init__(reason)


def _slot_rows(playbook: Any) -> list[Mapping[str, Any]]:
    if isinstance(playbook, Mapping):
        slots = playbook.get("slots")
    else:
        slots = getattr(playbook, "slots", None)
    if callable(getattr(slots, "all", None)):
        slots = slots.all()
    rows = list(slots or ())
    normalized: list[Mapping[str, Any]] = []
    for row in rows:
        if isinstance(row, Mapping):
            normalized.append(row)
        else:
            normalized.append(
                {
                    "key": row.key,
                    "slot_type": row.slot_type,
                    "required": bool(row.required),
                    "default_rule": row.default_rule,
                }
            )
    return sorted(normalized, key=lambda row: normalize_slot_key(row.get("key")))


def _binding_row(binding: Any) -> Mapping[str, Any]:
    if isinstance(binding, Mapping):
        return binding
    return {
        "slot_key": binding.slot_key,
        "source_ref": binding.source_ref,
        "selector": getattr(binding, "selector", ""),
        "freshness_min": getattr(binding, "freshness_min", None),
    }


def _as_aware(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt_timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=dt_timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt_timezone.utc)
    return None


def _check_freshness(
    slot_key: str,
    binding: Mapping[str, Any],
    source_ref: str,
    source: Mapping[str, Any],
) -> None:
    freshness_min = _as_aware(binding.get("freshness_min"))
    if freshness_min is None:
        return
    observed = None
    for key in ("as_of", "observed_at"):
        observed = _as_aware(source.get(key))
        if observed is not None:
            break
    if observed is None:
        raise SlotSourceGap(
            slot_key,
            source_ref,
            f"{source_ref} has no as_of for the freshness bound",
        )
    if observed < freshness_min:
        raise SlotSourceGap(
            slot_key,
            source_ref,
            (
                f"{source_ref} is stale for slot {slot_key} (as of "
                f"{observed.isoformat()} is before the required "
                f"{freshness_min.isoformat()})"
            ),
        )


def _select(
    slot_key: str,
    source_ref: str,
    source: Mapping[str, Any],
    selector: str,
) -> Any:
    """Walk the declared selector inside the one declared source (C1)."""

    current: Any = source
    parts = selector.split(".")
    for index, part in enumerate(parts):
        if not isinstance(current, Mapping):
            raise SlotSourceGap(
                slot_key,
                source_ref,
                f"{source_ref} has an ambiguous {selector}",
            )
        if part not in current:
            raise SlotSourceGap(
                slot_key,
                source_ref,
                f"{source_ref} has no {selector}",
            )
        current = current[part]
        if isinstance(current, (list, tuple)) and index < len(parts) - 1:
            raise SlotSourceGap(
                slot_key,
                source_ref,
                f"{source_ref} has an ambiguous {selector}",
            )
    if current is None or (isinstance(current, str) and not current.strip()):
        raise SlotSourceGap(
            slot_key,
            source_ref,
            f"{source_ref} has no {selector}",
        )
    return current


def _type_gap(slot_key: str, source_ref: str, selector: str, slot_type: str) -> SlotSourceGap:
    return SlotSourceGap(
        slot_key,
        source_ref,
        f"{source_ref} value at {selector} is not a {slot_type}",
    )


def _coerce_resolved(
    slot_key: str,
    source_ref: str,
    selector: str,
    slot_type: str,
    value: Any,
) -> Any:
    if slot_type == PlaybookSlot.SlotType.LIST:
        if not isinstance(value, (list, tuple)) or not value:
            raise _type_gap(slot_key, source_ref, selector, slot_type)
        return list(value)
    if isinstance(value, (list, tuple, dict)) or isinstance(value, bool):
        raise _type_gap(slot_key, source_ref, selector, slot_type)
    text = str(value)
    if slot_type == PlaybookSlot.SlotType.DATE:
        try:
            date.fromisoformat(text.strip())
        except ValueError as exc:
            raise _type_gap(slot_key, source_ref, selector, slot_type) from exc
    return text


def _default_value(slot_key: str, slot_type: str, default_rule: str) -> Any:
    if slot_type == PlaybookSlot.SlotType.LIST:
        try:
            parsed = json.loads(default_rule)
        except ValueError as exc:
            raise SlotSourceGap(
                slot_key,
                "",
                f"{slot_key} operator default is not a {slot_type}",
            ) from exc
        if not isinstance(parsed, list) or not parsed:
            raise SlotSourceGap(
                slot_key,
                "",
                f"{slot_key} operator default is not a {slot_type}",
            )
        return parsed
    if slot_type == PlaybookSlot.SlotType.DATE:
        try:
            date.fromisoformat(default_rule.strip())
        except ValueError as exc:
            raise SlotSourceGap(
                slot_key,
                "",
                f"{slot_key} operator default is not a {slot_type}",
            ) from exc
    return default_rule


def resolve_playbook_slots(
    *,
    playbook: Any,
    bindings: Iterable[Any],
    sources: Mapping[str, Any],
) -> dict[str, Any]:
    """Resolve every declared slot of ``playbook`` from its declared bindings.

    Returns ``{slot_key: resolved_value}`` with one entry per declared slot
    (unbound optional slots resolve to ``None``). Raises ``SlotSourceGap`` on
    the first gap it can prove; slots are processed in sorted key order so the
    reported gap is deterministic.
    """

    slots = _slot_rows(playbook)
    binding_by_slot: dict[str, Mapping[str, Any]] = {}
    for binding in bindings or ():
        row = _binding_row(binding)
        slot_key = normalize_slot_key(row.get("slot_key"), field_name="slot_key")
        if slot_key in binding_by_slot:
            raise SlotSourceGap(
                slot_key,
                str(row.get("source_ref") or ""),
                f"{slot_key} is bound more than once; declare exactly one source per slot",
            )
        binding_by_slot[slot_key] = row
    declared = {normalize_slot_key(row.get("key")) for row in slots}
    for slot_key, row in sorted(binding_by_slot.items()):
        if slot_key not in declared:
            raise SlotSourceGap(
                slot_key,
                str(row.get("source_ref") or ""),
                f"{slot_key} is bound but not declared as a playbook slot",
            )

    resolved: dict[str, Any] = {}
    for row in slots:
        slot_key = normalize_slot_key(row.get("key"))
        slot_type = str(row.get("slot_type") or PlaybookSlot.SlotType.TEXT).strip()
        binding = binding_by_slot.get(slot_key)
        if binding is not None:
            source_ref = str(binding.get("source_ref") or "").strip()
            selector = str(binding.get("selector") or "").strip()
            source = sources.get(source_ref) if isinstance(sources, Mapping) else None
            if source is None:
                raise SlotSourceGap(
                    slot_key,
                    source_ref,
                    f"{source_ref} is not available",
                )
            if not isinstance(source, Mapping):
                source = {"value": source}
            _check_freshness(slot_key, binding, source_ref, source)
            value = _select(slot_key, source_ref, source, selector)
            resolved[slot_key] = _coerce_resolved(
                slot_key, source_ref, selector, slot_type, value
            )
            continue
        default_rule = row.get("default_rule")
        if default_rule:
            resolved[slot_key] = _default_value(slot_key, slot_type, str(default_rule))
            continue
        if row.get("required"):
            raise SlotSourceGap(
                slot_key,
                "",
                (
                    f"{slot_key} is required and has neither a source binding "
                    "nor an operator default"
                ),
            )
        resolved[slot_key] = None
    return resolved


__all__ = ["SlotSourceGap", "resolve_playbook_slots"]
