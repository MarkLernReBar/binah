"""Context Profiles adapter for Organization Knowledge profile-lens previews.

The resolver is the half of the boundary this app owns: given an authenticated
organization and a profile reference (slug or UUID), return that organization's
one ACTIVE profile as the identity plus its server-compiled selection lens, or
``None``. The Organization Knowledge surface owns the other half -- it stores the
resolver and calls it while compiling a preview -- so neither module imports the
other's services.

THE BOUNDARY IMPORT IS LAZY, AND ONLY THE BOUNDARY
--------------------------------------------------
``organization_knowledge.context_profile_lenses`` is imported inside the two
functions below rather than at module scope. That is not a fallback: this app's
``ready()`` binds the resolver ONLY when the Organization Knowledge app is
composed (see ``apps.py``), and a module-scope import would make merely importing
this adapter depend on that app's whole service graph -- including Models that
are unavailable when the app is not installed. Nothing about the resolution rule
changes; the import merely happens where composition is already known.
"""

from __future__ import annotations

import uuid
from typing import Any


def _looks_like_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except (TypeError, ValueError):
        return False
    return True


def resolve_organization_knowledge_profile_lens(
    organization: Any,
    profile_ref: str,
) -> Any | None:
    """Return one active profile from the authenticated organization only."""

    from organization_knowledge.context_profile_lenses import ResolvedContextProfileLens

    from .models import ContextProfile
    from .selectors import context_profile_selection_lens
    from .tenant_scope import bound_organization_leg

    # ``objects`` is replaced by a context-scoped manager in this tree
    # (``tenancy.scoping``), so a read outside an ambient organization returns
    # nothing -- and the lens would silently resolve to "no such profile" for a
    # profile that exists. The unscoped manager with an explicit organization
    # filter is the tenant boundary, inside the leg that binds the read.
    def _profiles():
        return getattr(ContextProfile, "all_objects", ContextProfile._base_manager).filter(
            organization=organization,
            is_active=True,
        )

    with bound_organization_leg(organization):
        if _looks_like_uuid(profile_ref):
            profile = _profiles().filter(id=profile_ref).first()
        else:
            profile = _profiles().filter(slug=profile_ref).first()
    if profile is None:
        return None
    return ResolvedContextProfileLens(
        id=str(profile.id),
        slug=profile.slug,
        name=profile.name,
        revision=profile.contract_version,
        selection_lens=context_profile_selection_lens(profile),
    )


def register_organization_knowledge_profile_lens() -> None:
    """Bind the Context Profile owner to the provider-neutral read boundary."""

    from organization_knowledge.context_profile_lenses import (
        register_context_profile_lens_resolver,
    )

    register_context_profile_lens_resolver(resolve_organization_knowledge_profile_lens)
