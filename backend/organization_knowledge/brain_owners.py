"""Who a Brain row belongs to, as a name a person recognises.

Rows store an actor reference (``user:8``). Screens show the person's name, never the
reference and never a bare "a teammate". Lookups are scoped to one organisation, so a
reference to a user of another organisation resolves to "Owner not recorded" rather than
leaking a name across tenants.
"""

from __future__ import annotations

from typing import Iterable

UNKNOWN_OWNER = "Owner not recorded"
_NON_PEOPLE = {"aria": "Aria", "system": "Brain maintenance", "agent": "An automated process"}


def _user_id(ref: str) -> int | None:
    text = str(ref or "").strip()
    if text.startswith("user:"):
        text = text[len("user:") :]
    return int(text) if text.isdigit() else None


def owner_names(organization_id, refs: Iterable[str]) -> dict[str, str]:
    """``{ref: name}`` for every reference given, in one query."""

    from users.models import UserProfile

    refs = {str(ref or "").strip() for ref in refs if str(ref or "").strip()}
    ids = {uid for uid in (_user_id(ref) for ref in refs) if uid is not None}
    names: dict[int, str] = {}
    if ids:
        profiles = UserProfile.objects.filter(
            organization_id=organization_id, user_id__in=ids
        ).select_related("user")
        for profile in profiles:
            user = profile.user
            names[user.id] = user.get_full_name().strip() or user.get_username()
    resolved: dict[str, str] = {}
    for ref in refs:
        uid = _user_id(ref)
        if uid is not None:
            resolved[ref] = names.get(uid, UNKNOWN_OWNER)
        else:
            resolved[ref] = _NON_PEOPLE.get(ref.split(":", 1)[0].lower(), UNKNOWN_OWNER)
    return resolved


def owner_name(organization_id, ref: str) -> str:
    return owner_names(organization_id, [ref]).get(str(ref or "").strip(), UNKNOWN_OWNER)


DOMAIN_OWNERS_SETTING = "brain_domain_owners"


def _normalized_actor_refs(values: object) -> set[str]:
    if not isinstance(values, (list, tuple, set)):
        return set()
    out: set[str] = set()
    for item in values:
        text = str(item or "").strip()
        uid = _user_id(text)
        if uid is not None and text.startswith("user:"):
            out.add(f"user:{uid}")
    return out


def is_domain_reviewer(
    organization_id,
    actor_id: str,
    *,
    page: object = None,
    page_type: str = "",
    folder: str = "",
    slug: str = "",
) -> bool:
    """Return True only when ``actor_id`` is a verified member of ``organization_id``
    explicitly delegated in ``Organization.settings['brain_domain_owners']`` for the
    target page's group, page_type, folder, or slug.

    Display names (such as ``business_metadata['owner']``) never grant authority.
    """
    from users.models import Organization, UserProfile

    from .business_pages import page_group

    text = str(actor_id or "").strip()
    if not text.startswith("user:"):
        return False
    uid = _user_id(text)
    if uid is None:
        return False
    canonical_actor = f"user:{uid}"
    if not UserProfile.objects.filter(organization_id=organization_id, user_id=uid).exists():
        return False
    organization = Organization.objects.filter(id=organization_id).first()
    if organization is None or not isinstance(organization.settings, dict):
        return False
    config = organization.settings.get(DOMAIN_OWNERS_SETTING)
    if not isinstance(config, dict):
        return False

    resolved_type = str(getattr(page, "page_type", None) or page_type or "").strip().lower()
    resolved_folder = str(getattr(page, "folder", None) or folder or "").strip().lower()
    resolved_slug = str(getattr(page, "slug", None) or slug or "").strip().lower()
    resolved_group = (page_group(resolved_type) or "").strip().lower()

    for bucket_key, target_key in (
        ("groups", resolved_group),
        ("page_types", resolved_type),
        ("folders", resolved_folder),
        ("slugs", resolved_slug),
    ):
        if not target_key:
            continue
        bucket = config.get(bucket_key)
        if isinstance(bucket, dict):
            allowed = _normalized_actor_refs(bucket.get(target_key))
            if canonical_actor in allowed:
                return True
    return False

