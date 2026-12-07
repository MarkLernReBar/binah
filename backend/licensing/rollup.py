"""Monthly usage rollups for billing export hot paths."""

from __future__ import annotations

from datetime import date

from django.db.models import F

from licensing.models import UsageRollup
from licensing.org_binding import _bind_task_organization_guc


def period_start_for(dt) -> date:
    return date(dt.year, dt.month, 1)


def increment_usage_rollup(organization, meter_key: str, quantity: int, *, when) -> UsageRollup:
    """Increment one monthly rollup row, under the tenant's ``app.org_id``.

    ``licensing_usagerollup`` carries an organization and a fail-closed policy,
    so an unset ``app.org_id`` refuses the insert/update and blanks the read
    under the non-owner ``cc_app`` role. The bind-record-aware idiom binds the
    row's tenant; a caller that already holds a live matching bind gets a clean
    no-op (the three in-``services.py`` callers at ``:364``, ``:617`` and ``:780``
    all run inside such a bind).
    """

    identity = getattr(organization, "id", organization)
    with _bind_task_organization_guc(identity):
        period_start = period_start_for(when)
        rollup, created = UsageRollup.objects.get_or_create(
            organization=organization,
            meter_key=meter_key,
            period_start=period_start,
            defaults={"quantity_total": 0},
        )
        if created:
            UsageRollup.objects.filter(pk=rollup.pk).update(quantity_total=quantity)
        else:
            UsageRollup.objects.filter(pk=rollup.pk).update(
                quantity_total=F("quantity_total") + quantity
            )
        rollup.refresh_from_db()
    return rollup
