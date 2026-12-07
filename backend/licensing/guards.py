"""DRF and runtime guards backed by compiled entitlements."""

from __future__ import annotations

from rest_framework.exceptions import PermissionDenied

from licensing import services as licensing_services
from licensing.constants import METER_TO_CAPABILITY


def require_entitlement(organization, feature_key: str, *, operation: str = "access") -> None:
    if not licensing_services.check(organization, feature_key):
        raise PermissionDenied(f"Organization is not licensed for '{feature_key}' ({operation}).")


def require_meter_quota(organization, meter_key: str, quantity: int = 1) -> None:
    capability = METER_TO_CAPABILITY.get(meter_key)
    if capability and not licensing_services.check(organization, capability):
        raise PermissionDenied(f"Capability disabled: {capability}")
    remaining = licensing_services.quota_remaining(organization, meter_key)
    if remaining is not None and quantity > remaining:
        raise PermissionDenied(
            f"Quota exceeded for {meter_key}: requested {quantity}, remaining {remaining}"
        )
