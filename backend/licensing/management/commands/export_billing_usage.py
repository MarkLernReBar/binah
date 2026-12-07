"""Export per-organization usage totals for billing (Stripe-ready JSON)."""

from __future__ import annotations

import json
from datetime import datetime

from django.core.management.base import BaseCommand
from django.db.models import Sum
from django.utils import timezone

from licensing.models import UsageEvent
from users.models import Organization


class Command(BaseCommand):
    help = "Export aggregated usage by organization and meter_key for a billing period."

    def add_arguments(self, parser):
        parser.add_argument(
            "--period-start",
            dest="period_start",
            help="ISO period start (default: first day of current month UTC)",
        )
        parser.add_argument(
            "--period-end",
            dest="period_end",
            help="ISO period end (default: now UTC)",
        )

    def handle(self, *args, **options):
        now = timezone.now()
        period_start = options.get("period_start")
        period_end = options.get("period_end")
        if period_start:
            start = datetime.fromisoformat(period_start.replace("Z", "+00:00"))
        else:
            start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = datetime.fromisoformat(period_end.replace("Z", "+00:00")) if period_end else now

        rows = []
        for org in Organization.objects.order_by("slug"):
            usage = (
                UsageEvent.objects.filter(
                    organization=org,
                    created_at__gte=start,
                    created_at__lte=end,
                    outcome__in=(
                        UsageEvent.Outcome.LEGACY,
                        UsageEvent.Outcome.COMMITTED,
                    ),
                )
                .values("meter_key")
                .annotate(total=Sum("quantity"))
            )
            meters = {row["meter_key"]: int(row["total"] or 0) for row in usage}
            if not meters:
                continue
            rows.append(
                {
                    "organization_id": str(org.id),
                    "organization_slug": org.slug,
                    "period_start": start.isoformat(),
                    "period_end": end.isoformat(),
                    "meters": meters,
                }
            )

        payload = {
            "schema": "binah.billing_export.v1",
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "organizations": rows,
        }
        self.stdout.write(json.dumps(payload, indent=2))
