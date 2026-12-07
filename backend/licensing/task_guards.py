"""Celery task helpers for entitlement enforcement."""

from __future__ import annotations

from licensing.guards import require_entitlement


def assert_task_entitlement(organization, feature_key: str, *, task_name: str) -> None:
    require_entitlement(organization, feature_key, operation=task_name)
