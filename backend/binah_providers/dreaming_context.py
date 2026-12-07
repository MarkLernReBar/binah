"""The trusted context one dreaming night runs under.

A night is a system task, not a person's request. It therefore carries:

* a system actor id (``system:...``), never a user id,
* an explicit permission scope, so the write it may make is named,
* a purpose and a reason supplied by the caller that dispatched it,
* a request id of its own, derived from organization and night, so a replayed
  night is recogniseable and never collides with the consolidation receipt that
  shares the schedule.

The consumer builds its own request-context object from these fields; this module
supplies them as a typed value so the night's identity is decided in one place
and can be tested without the consumer. A blank reason is refused: an unattributed
system write is exactly what the reason field exists to prevent.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

#: The scope a night needs: it proposes and records knowledge.
DREAMING_PERMISSION_SCOPE: tuple[str, ...] = ("organization_knowledge:write",)
SYSTEM_ACTOR_PREFIX = "system:"
DREAMING_ACTOR_ID = "system:binah-providers-dreaming"
DREAMING_PURPOSE = (
    "Nightly dreaming: propose what the platform noticed, with its sources."
)


class DreamingContextError(ValueError):
    """A dreaming context that must not be issued."""


@dataclass(frozen=True, slots=True)
class DreamingRunContext:
    """The identity and authority of one organization's night."""

    organization_id: str
    night: date
    actor_id: str
    system_actor_reason: str
    purpose: str = DREAMING_PURPOSE
    permission_scope: tuple[str, ...] = DREAMING_PERMISSION_SCOPE
    request_id: str = ""
    access_grants: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        try:
            normalized = str(uuid.UUID(str(self.organization_id)))
        except (TypeError, ValueError) as exc:
            raise DreamingContextError("a dreaming night needs a real organization id") from exc
        object.__setattr__(self, "organization_id", normalized)
        if not isinstance(self.night, date):
            raise DreamingContextError("a dreaming night needs a calendar date")
        if not str(self.actor_id or "").strip().startswith(SYSTEM_ACTOR_PREFIX):
            raise DreamingContextError("a dreaming actor id must use the system: prefix")
        if not str(self.system_actor_reason or "").strip():
            raise DreamingContextError("a dreaming night needs a stated reason")
        if not self.permission_scope:
            raise DreamingContextError("a dreaming night needs a permission scope")
        object.__setattr__(
            self,
            "request_id",
            str(self.request_id or "").strip()
            or f"binah-dreaming:{normalized}:{self.night.isoformat()}",
        )
        object.__setattr__(self, "access_grants", tuple(self.access_grants))

    @classmethod
    def for_organization(
        cls,
        organization_id: Any,
        night: date,
        *,
        reason: str,
        actor_id: str = DREAMING_ACTOR_ID,
        purpose: str = DREAMING_PURPOSE,
        permission_scope: Sequence[str] = DREAMING_PERMISSION_SCOPE,
        access_grants: Sequence[str] = (),
    ) -> DreamingRunContext:
        return cls(
            organization_id=str(organization_id),
            night=night,
            actor_id=actor_id,
            system_actor_reason=reason,
            purpose=purpose,
            permission_scope=tuple(permission_scope),
            access_grants=tuple(access_grants),
        )

    def as_system_principal(self) -> Mapping[str, Any]:
        """Keyword arguments for a consumer's system-principal context factory.

        Named keys only: a consumer must not be able to treat this value as
        authorization for some other organization or actor.
        """

        return {
            "organization": self.organization_id,
            "actor_id": self.actor_id,
            "permission_scope": self.permission_scope,
            "purpose": self.purpose,
            "request_id": self.request_id,
            "access_grants": self.access_grants,
            "system_actor_reason": self.system_actor_reason,
        }


__all__ = [
    "DREAMING_ACTOR_ID",
    "DREAMING_PERMISSION_SCOPE",
    "DREAMING_PURPOSE",
    "DreamingContextError",
    "DreamingRunContext",
    "SYSTEM_ACTOR_PREFIX",
]
