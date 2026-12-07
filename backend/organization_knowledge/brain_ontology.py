"""The Brain's role, predicate and kind-alias vocabulary, as plain data.

This module has no Django and no contract imports, so a model, a read path and a
test can all use it without an import cycle. ``object_types`` re-exports the role
vocabulary and the alias map next to the closed kinds; the declarations live here
once.

What each piece means (see ``claudedocs/brain-ontology/PROPOSAL.md``, sections 3 and 6):

* A **role** says how an organization relates to the tenant: ``self``, ``customer``,
  ``competitor`` and so on. It is multi-valued and time-bound, and it never changes
  the page's kind. Each entry is ``{role, valid_from, valid_to, source_ref, status}``.
* A **predicate** types one link between two pages. The core list is closed. A tenant
  may add ``tenant:`` predicates, and each one must name a core parent so a reader
  that only knows the core list still understands the link.
* A **kind alias** resolves a stored or wire value to the canonical ontology kind. It
  changes no wire value: ``BusinessType`` stays as it is.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

#: The core role vocabulary, in display order.
ROLE_VOCABULARY: tuple[str, ...] = (
    "self",
    "customer",
    "prospect",
    "competitor",
    "partner",
    "vendor",
    "investor",
    "other",
    "unknown",
)
TENANT_NAMESPACE = "tenant:"
#: The longest name a tenant role or tenant predicate may have after ``tenant:``.
TENANT_TERM_MAX = 60
#: A tenant term is one short word: lowercase letters, digits, ``_`` and ``-``. It never
#: holds a space, a line break or markup, because the text goes into Aria's context.
_TENANT_TERM_RE = re.compile(rf"^tenant:[a-z0-9][a-z0-9_-]{{0,{TENANT_TERM_MAX - 1}}}$")
_KEPT_WHITESPACE = "\n\r\t"

#: ``accepted`` roles serve reads and the library. ``proposed`` roles wait for a person.
ROLE_STATUS_ACCEPTED = "accepted"
ROLE_STATUS_PROPOSED = "proposed"
ROLE_STATUSES: tuple[str, ...] = (ROLE_STATUS_ACCEPTED, ROLE_STATUS_PROPOSED)

#: Roles that name a relationship. ``unknown`` and ``other`` never group an organization.
ROLE_ENTRY_KEYS = frozenset({"role", "valid_from", "valid_to", "source_ref", "status"})

#: Stored and wire kind values resolved to the canonical ontology kind. The wire's
#: closed ``BusinessType`` is not changed by this map.
ONTOLOGY_KIND_ALIASES: Mapping[str, str] = {
    "account": "organization",
    "company": "organization",
    "outcome": "event",
}

#: The 19 core predicates (PROPOSAL.md section 3.6), in contract order.
CORE_PREDICATES: tuple[str, ...] = (
    "competes_with",
    "offers",
    "uses",
    "integrates_with",
    "replaces",
    "owned_by",
    "invests_in",
    "partners_with",
    "works_at",
    "reports_to",
    "sells_to",
    "member_of",
    "targets",
    "evidences",
    "governs",
    "answers",
    "part_of",
    "serves",
    "related_to",
)

LINK_STATUSES: tuple[str, ...] = ("proposed", "accepted", "superseded", "retracted")
LINK_CONFIDENCES: tuple[str, ...] = ("high", "medium", "low")


class OntologyError(ValueError):
    """A role entry or predicate that the vocabulary refuses, named in the message."""


def ontology_kind(value: str | None) -> str:
    """The canonical ontology kind for a stored or wire kind (``account`` -> ``organization``)."""

    text = str(value or "").strip()
    return ONTOLOGY_KIND_ALIASES.get(text, text)


def clean_term(value: object) -> str:
    """Strip invisible control characters and the ends, and lower-case a ``tenant:`` term.

    A line break or tab is kept on purpose, so :func:`is_tenant_term` refuses it by name
    instead of joining two lines into one word.
    """

    text = "".join(
        ch
        for ch in str(value or "")
        if ch in _KEPT_WHITESPACE or unicodedata.category(ch) not in ("Cc", "Cf")
    ).strip()
    return text.lower() if text.lower().startswith(TENANT_NAMESPACE) else text


def is_tenant_term(value: str) -> bool:
    """A ``tenant:`` term that is short, single-line plain text with no markup."""

    return bool(_TENANT_TERM_RE.match(str(value)))


def is_valid_role(value: object) -> bool:
    text = str(value or "").strip()
    return text in ROLE_VOCABULARY or is_tenant_term(text)


def resolve_predicate(predicate: str, parent: str | None = None) -> tuple[str, str | None]:
    """Return ``(core_predicate, tenant_label)`` for a predicate, or refuse it by name.

    A core predicate resolves to itself. A ``tenant:`` predicate needs a core parent and
    resolves to that parent, and its own name is kept as the label. A tenant predicate
    with no parent, or with a parent that is not core, is refused rather than mapped to
    ``related_to`` by silence.
    """

    text = clean_term(predicate)
    if text in CORE_PREDICATES:
        if parent not in (None, "", text):
            raise OntologyError(f"{text!r} is a core predicate and takes no parent")
        return text, None
    if is_tenant_term(text):
        if parent not in CORE_PREDICATES:
            raise OntologyError(
                f"tenant predicate {text!r} must name a core parent: {', '.join(CORE_PREDICATES)}"
            )
        return str(parent), text
    raise OntologyError(
        f"unknown predicate {text[:80]!r}; use a core predicate ({', '.join(CORE_PREDICATES)}) "
        f"or a {TENANT_NAMESPACE} predicate with a core parent"
    )


def _iso(value: object) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    text = str(value)
    try:
        datetime.fromisoformat(text)
    except ValueError as exc:
        raise OntologyError(f"{text!r} is not an ISO date") from exc
    return text


def normalize_role_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    """One role entry in storage shape, or a refusal that names the field."""

    if not isinstance(entry, Mapping):
        raise OntologyError("a role entry must be an object")
    unknown = sorted(set(entry) - ROLE_ENTRY_KEYS)
    if unknown:
        raise OntologyError(f"role entry has unknown fields: {', '.join(unknown)}")
    role = clean_term(entry.get("role"))
    if not is_valid_role(role):
        raise OntologyError(
            f"unknown role {role[:80]!r}; use {', '.join(ROLE_VOCABULARY)} or a {TENANT_NAMESPACE} "
            f"role of 1 to {TENANT_TERM_MAX} characters: lowercase letters, digits, - and _"
        )
    status = str(entry.get("status") or "").strip()
    if status not in ROLE_STATUSES:
        raise OntologyError(f"role status must be one of {', '.join(ROLE_STATUSES)}")
    valid_from, valid_to = _iso(entry.get("valid_from")), _iso(entry.get("valid_to"))
    if valid_from and valid_to and _moment(valid_to) < _moment(valid_from):
        raise OntologyError("valid_to must not be before valid_from")
    return {
        "role": role,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "source_ref": str(entry.get("source_ref") or "").strip(),
        "status": status,
    }


def normalize_roles(entries: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]] | None:
    """Roles in storage shape. ``None`` stays ``None``: no role was ever recorded."""

    if entries is None:
        return None
    if isinstance(entries, (str, bytes, Mapping)):
        raise OntologyError("roles must be a list of role entries")
    return [normalize_role_entry(entry) for entry in entries]


def _moment(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def is_current(entry: Mapping[str, Any], *, now: datetime | None = None) -> bool:
    """Whether the entry covers ``now``: started (or undated) and not ended."""

    moment = _moment(now) or datetime.now(timezone.utc)
    try:
        valid_to, valid_from = _moment(entry.get("valid_to")), _moment(entry.get("valid_from"))
    except ValueError:
        return False
    return not (valid_to and valid_to <= moment) and not (valid_from and valid_from > moment)


def accepted_roles(
    entries: Iterable[Mapping[str, Any]] | None, *, now: datetime | None = None
) -> list[str]:
    """The role names that count as knowledge: accepted, current, and not ``unknown``.

    Only an accepted role serves a read or groups the library. A proposed role waits for
    a person, and ``unknown`` is the absence of a role, never a role.
    """

    found: list[str] = []
    for entry in entries or ():
        if (
            isinstance(entry, Mapping)
            and entry.get("status") == ROLE_STATUS_ACCEPTED
            and entry.get("role") not in (None, "", "unknown")
            and is_current(entry, now=now)
            and entry["role"] not in found
        ):
            found.append(str(entry["role"]))
    return found


__all__ = [
    "CORE_PREDICATES",
    "LINK_CONFIDENCES",
    "LINK_STATUSES",
    "ONTOLOGY_KIND_ALIASES",
    "OntologyError",
    "ROLE_STATUSES",
    "ROLE_STATUS_ACCEPTED",
    "ROLE_STATUS_PROPOSED",
    "ROLE_VOCABULARY",
    "TENANT_NAMESPACE",
    "TENANT_TERM_MAX",
    "accepted_roles",
    "clean_term",
    "is_current",
    "is_tenant_term",
    "is_valid_role",
    "normalize_role_entry",
    "normalize_roles",
    "ontology_kind",
    "resolve_predicate",
]
