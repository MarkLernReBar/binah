"""Read normalized workspace phrases and the sole default profile’s word budget."""

from __future__ import annotations

import re
from typing import Any

from tenancy.connection_manager import current_tenant_db_alias

from .models import ContextProfile
from .tenant_scope import tenant_database_unit_if_unbound

# Strict "lo-hi". Anything else -- "abc", "120-60", "60..120", a bare number, a
# non-string -- reads as unset rather than raising or being coerced.
_WORD_BUDGET_RE = re.compile(r"^\s*(\d{1,6})\s*-\s*(\d{1,6})\s*$")

# The constraint key the source's Brain-seeding command writes. Named here so
# the writer and this reader share one spelling.
EMAIL_WORD_BUDGET_KEY = "email_word_budget"


def _manager(model):
    """Unscoped manager access, mirroring ``selectors._manager``."""

    return getattr(model, "all_objects", model._base_manager)


def normalize_banned_phrase(value: Any) -> str:
    """Lower-cased, whitespace-collapsed form of a banned phrase.

    Punctuation-tolerant by construction: runs of non-alphanumeric characters
    collapse to a single space, so ``"Let's circle back!"`` and
    ``"lets circle back"`` normalize alike. Returns ``""`` for anything that
    normalizes to nothing. Kept although the phrase half is unset today, because
    it is the normalizer the writer and the reader must agree on when that half
    lands.
    """

    collapsed = re.sub(r"[^0-9a-z]+", " ", str(value or "").lower())
    return " ".join(collapsed.split())


def _read_words_to_avoid(organization) -> list[str]:
    """The organization's normalized banned phrases; ``[]`` when unreadable."""

    settings = getattr(organization, "settings", None)
    brand_voice = settings.get("brand_voice") if isinstance(settings, dict) else None
    if not isinstance(brand_voice, dict):
        return []
    raw = brand_voice.get("words_to_avoid")
    if not isinstance(raw, list):
        return []
    phrases: list[str] = []
    for value in raw:
        if not isinstance(value, str):
            continue
        normalized = normalize_banned_phrase(value)
        if normalized and normalized not in phrases:
            phrases.append(normalized)
    return phrases


def parse_word_budget(value: Any) -> tuple[int, int] | None:
    """Parse ``"lo-hi"`` into ``(lo, hi)``, or ``None`` when unusable.

    ``lo`` must not exceed ``hi``: a descending range is malformed rather than an
    invitation to swap the ends. See the module docstring.
    """

    if not isinstance(value, str):
        return None
    match = _WORD_BUDGET_RE.match(value)
    if match is None:
        return None
    low, high = int(match.group(1)), int(match.group(2))
    if low > high:
        return None
    return (low, high)


def _read_word_budget(organization) -> tuple[int, int] | None:
    """The org's sole active default profile budget; ``None`` when unset/ambiguous."""

    defaults = list(
        _manager(ContextProfile)
        .filter(organization=organization)
        .filter(is_default=True, is_active=True)
        .order_by("id")[:2]
    )
    if len(defaults) != 1:
        return None
    constraints = getattr(defaults[0], "constraints", None)
    if not isinstance(constraints, dict):
        return None
    return parse_word_budget(constraints.get(EMAIL_WORD_BUDGET_KEY))


def brain_style_limits_for_organization(organization) -> dict[str, Any]:
    """Read both limits for ``organization``.

    Missing or malformed *values* degrade to "not set" -- never an exception --
    because this runs on the send path where a cosmetic config gap must not fail
    a send. A genuine database error propagates, and a live bind or ambient
    context for ANOTHER organization raises ``TenantScopeError`` from the leaf
    unit: a conflicting scope is a caller defect, not a config gap.

    An organization that is ``None`` or has no primary key returns "not set"
    before the leaf unit and opens no database unit.

    Workspace settings own the phrase list. The default profile owns the word budget.
    """

    if organization is None or getattr(organization, "pk", None) is None:
        return {"words_to_avoid": [], "word_budget": None}
    with tenant_database_unit_if_unbound(
        organization.pk, using=current_tenant_db_alias()
    ):
        return {
            "words_to_avoid": _read_words_to_avoid(organization),
            "word_budget": _read_word_budget(organization),
        }
