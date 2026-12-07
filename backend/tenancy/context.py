"""Ambient tenant (organization) context for request and worker paths.

Ported from ``backend/tenancy/context.py``. The contextvar is the ONE ambient
organization authority: the middleware sets it per request, the scoped managers
read it, and nothing else invents a second source.
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Iterator, Optional
from uuid import UUID

_current_organization_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "tenancy_organization_id",
    default=None,
)
_current_organization: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "tenancy_organization",
    default=None,
)

#: Task/header key for carrying an organization into a worker. Not read by the
#: HTTP middleware; kept here so a worker substrate has one documented name.
ORGANIZATION_ID_TASK_HEADER = "binah_organization_id"


def get_current_organization_id() -> Optional[str]:
    value = _current_organization_id.get()
    return str(value) if value else None


def get_current_organization() -> Any | None:
    return _current_organization.get()


def set_current_organization(organization: Any | None) -> None:
    if organization is None:
        _current_organization_id.set(None)
        _current_organization.set(None)
        return
    org_id = getattr(organization, "id", None)
    _current_organization_id.set(str(org_id) if org_id is not None else None)
    _current_organization.set(organization)


def set_current_organization_id(organization_id: str | UUID | None) -> None:
    if organization_id is None:
        _current_organization_id.set(None)
        _current_organization.set(None)
        return
    _current_organization_id.set(str(organization_id))
    _current_organization.set(None)


def clear_current_organization() -> None:
    _current_organization_id.set(None)
    _current_organization.set(None)


@contextmanager
def organization_scope(
    organization: Any | None = None,
    *,
    organization_id: str | UUID | None = None,
) -> Iterator[None]:
    """Bind the ambient organization for the block, then RESTORE what was there.

    A bare setter leaks: it overwrites the caller's ambient and never puts it
    back, so the next authorization read for a different organization fails
    closed on a scope it did not choose. Restoring is a no-op on a request path
    (the middleware owns the lifetime) and essential on worker paths that nest.

    Both prior values are captured because the setters drop the cached object:
    restoring only the id would leave every later ``get_current_organization()``
    answering ``None`` while the id still looked right.
    """

    prior_id = get_current_organization_id()
    prior_organization = get_current_organization()
    if organization is not None:
        set_current_organization(organization)
    else:
        set_current_organization_id(organization_id)
    try:
        yield
    finally:
        if prior_organization is not None:
            set_current_organization(prior_organization)
        elif prior_id is not None:
            set_current_organization_id(prior_id)
        else:
            clear_current_organization()
