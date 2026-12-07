"""Header contract for a task that must arrive carrying its organization.

ONE FUNCTION, ONE JOB: take the headers a caller is about to publish and stamp
the organization the work belongs to, so the delivery can refuse to run without
one.

WHY THERE IS NO SEPARATE "REQUIRE" FLAG HERE, WHILE THE SOURCE TREE HAS ONE
----------------------------------------------------------------------------

The source stamps two keys: the organization id and a second
``require_org_context`` switch its worker guard reads to decide between
"organize this" and "refuse this". Binah's outbox has exactly one enforcement
point and it is in the envelope: ``task_outbox.envelope`` refuses a delivery
whose organization header is absent, is not a UUID, or disagrees with the ticket
it was published for. A second, unread switch here would be an inert key that
looks like enforcement, so it is deliberately not written. If a future worker
grows a "may run without an organization" leg, the flag belongs in that guard
and gets added to this function at the same time.

The organization id is VALIDATED rather than stamped blindly. A blank or
malformed id would be published and then refused at delivery, which turns a
programming error into a poison message that costs a retry cycle to diagnose.
Raising at publish time names the caller that got it wrong.
"""

from __future__ import annotations

from uuid import UUID

from tenancy.context import ORGANIZATION_ID_TASK_HEADER

__all__ = ["inject_org_context_headers"]


def inject_org_context_headers(headers: dict | None, organization_id: str) -> dict:
    """``headers`` plus this delivery's organization id.

    ``organization_id`` must be a UUID: a task that will be refused on arrival is
    better refused here, where the traceback names the publisher.
    """

    try:
        normalized = str(UUID(str(organization_id or "").strip()))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(
            "a task's organization header must be a UUID; refusing to publish "
            "a delivery the envelope will reject"
        ) from exc
    payload = dict(headers or {})
    payload[ORGANIZATION_ID_TASK_HEADER] = normalized
    return payload
