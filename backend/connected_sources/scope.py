"""Bind one organization to Postgres for the enclosing transaction.

This app's tables carry a fail-closed tenant policy, so an unbound read is an
empty read and an unbound write is refused. Refusing here, loudly, is what keeps
a mis-scoped connection from looking like "this workspace has no sources".

The GUC has exactly one writer (``tenancy.rls.bind_organization_session``); this
module only decides WHEN this app binds and what a failed bind means.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import connections

from tenancy.rls import bind_organization_session

from .errors import SourceScopeError


def bind_organization(organization_id: Any, *, using: str) -> None:
    """Bind ``organization_id`` for the current transaction on ``using``."""

    if connections[using].vendor != "postgresql":
        return
    if not getattr(settings, "TENANT_RLS_ENABLED", False):
        raise SourceScopeError(
            "connected sources require tenant row-level security to be enabled"
        )
    if not bind_organization_session(str(organization_id), using=using):
        raise SourceScopeError("the database organization scope could not be bound")


__all__ = ["bind_organization"]
