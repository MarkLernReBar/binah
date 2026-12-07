"""DRF permission classes backed by compiled entitlements."""

from __future__ import annotations

from rest_framework.permissions import BasePermission

from licensing.services import check, check_existing
from users.models import Organization


class EntitlementPermission(BasePermission):
    """
    Gate views on a required entitlement key.

    Set `required_entitlement` on the view or permission instance.
    """

    message = "Organization is not licensed for this capability."

    def __init__(self, entitlement_key: str | None = None) -> None:
        self.entitlement_key = entitlement_key

    def __call__(self):
        return self

    def has_permission(self, request, view) -> bool:
        key = self.entitlement_key or getattr(view, "required_entitlement", None)
        if not key:
            return True
        organization = getattr(request, "organization", None)
        if organization is None:
            profile = getattr(getattr(request, "user", None), "profile", None)
            organization = getattr(profile, "organization", None)
        if organization is None:
            return False
        return self._entitlement_enabled(organization, key)

    def _entitlement_enabled(self, organization: Organization, key: str) -> bool:
        return check(organization, key)


class ExistingEntitlementPermission(EntitlementPermission):
    """Gate metadata reads without creating a missing entitlement snapshot."""

    def _entitlement_enabled(self, organization: Organization, key: str) -> bool:
        return check_existing(organization, key)
