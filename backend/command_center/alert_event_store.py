"""Command Center alert persistence boundary."""

from __future__ import annotations

from typing import Any, Mapping

from django.db.models import Q

from .tenant_binding import bound_organization_leg
from .models import AlertDelivery, AlertEvent, AlertRoute, ScheduledSweepRun


def alert_open_status() -> str:
    """Return the status value for open alert events."""

    return str(AlertEvent.Status.OPEN)


def alert_acknowledged_status() -> str:
    """Return the status value for acknowledged alert events."""

    return str(AlertEvent.Status.ACKNOWLEDGED)


def alert_resolved_status() -> str:
    """Return the status value for resolved alert events."""

    return str(AlertEvent.Status.RESOLVED)


def alert_critical_severity() -> str:
    """Return the critical severity value for alert events."""

    return str(AlertEvent.Severity.CRITICAL)


def alert_error_severity() -> str:
    """Return the error severity value for alert events."""

    return str(AlertEvent.Severity.ERROR)


def alert_warning_severity() -> str:
    """Return the warning severity value for alert events."""

    return str(AlertEvent.Severity.WARNING)


def alert_info_severity() -> str:
    """Return the info severity value for alert events."""

    return str(AlertEvent.Severity.INFO)


def alert_high_severities() -> set[str]:
    """Return severities that require immediate operator attention."""

    return {alert_error_severity(), alert_critical_severity()}


def alert_command_center_channel() -> str:
    """Return the in-app channel name as a scalar.

    ADDED BECAUSE A CALLER OUTSIDE THIS APP MUST NOT IMPORT ``command_center.models``.
    The architecture gate refuses a module runtime/service that reaches control-plane
    state through the model layer, and ``backend/approvals/services.py`` records a
    sender-transition withdrawal alert. This accessor and the one below are the
    service-level spellings of the two members that caller needs, and they follow the
    shape of the ``alert_*_severity()`` helpers above for the same reason.
    """

    return str(AlertRoute.Channel.COMMAND_CENTER)


def no_send_alert_delivery_status() -> str:
    """Return the delivery status meaning "recorded, and deliberately never sent".

    See :func:`alert_command_center_channel` for why this is a function rather than a
    model import at the call site.
    """

    return str(AlertDelivery.Status.PENDING_NO_SEND)


def alert_severity_rank() -> dict[str, int]:
    """Return sort priority for alert severities."""

    return {
        alert_critical_severity(): 0,
        alert_error_severity(): 1,
        alert_warning_severity(): 2,
        alert_info_severity(): 3,
    }


def create_alert_event(
    *,
    organization: Any,
    run: Any = None,
    engine_key: str = "",
    module_key: str = "",
    provider_key: str = "",
    category: str,
    severity: str,
    title: str,
    message: str = "",
    audience: list[Any] | None = None,
    delivery_preferences: Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | None = None,
    dedupe_key: str = "",
) -> AlertEvent:
    """Create an alert event behind the Command Center persistence boundary."""

    with bound_organization_leg(organization):
        return AlertEvent.objects.create(
            organization=organization,
            run=run,
            engine_key=engine_key or (run.engine_key if run else ""),
            module_key=module_key,
            provider_key=provider_key,
            dedupe_key=str(dedupe_key or "").strip(),
            category=category,
            severity=severity,
            status=AlertEvent.Status.OPEN,
            title=title,
            message=message,
            audience=list(audience or []),
            delivery_preferences=dict(delivery_preferences or {}),
            payload=dict(payload or {}),
        )


def upsert_deduplicated_alert_event(
    *,
    organization: Any,
    dedupe_key: str,
    category: str,
    severity: str,
    title: str,
    message: str = "",
    engine_key: str = "",
    module_key: str = "",
    provider_key: str = "",
    audience: list[Any] | None = None,
    delivery_preferences: Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | None = None,
    using: str | None = None,
) -> tuple[AlertEvent, bool]:
    """Atomically create or refresh one organization-scoped alert."""

    normalized_key = str(dedupe_key or "").strip()
    if not normalized_key:
        raise ValueError("dedupe_key is required")
    alias = using or getattr(getattr(organization, "_state", None), "db", None)
    # THE PERSISTENCE BOUNDARY OWNS ITS SCOPE. The dedupe unique constraint is
    # ``(organization, dedupe_key)``, so an UNBOUND ``update_or_create`` through the
    # scoped manager cannot see the existing row and inserts a duplicate, which the
    # constraint then refuses -- a failure that reads like a race and is not one.
    with bound_organization_leg(organization, using=alias):
        return AlertEvent.objects.using(alias).update_or_create(
            organization=organization,
            dedupe_key=normalized_key,
            defaults={
                "engine_key": str(engine_key or "").strip(),
                "module_key": str(module_key or "").strip(),
                "provider_key": str(provider_key or "").strip(),
                "category": category,
                "severity": severity,
                "status": AlertEvent.Status.OPEN,
                "title": title,
                "message": message,
                "audience": list(audience or []),
                "delivery_preferences": dict(delivery_preferences or {}),
                "payload": dict(payload or {}),
                "resolved_at": None,
            },
        )


def resolve_deduplicated_alert_event(
    *,
    organization: Any,
    dedupe_key: str,
    resolved_at: Any,
    using: str | None = None,
) -> int:
    """Resolve one exact organization-scoped alert behind the store boundary."""

    normalized_key = str(dedupe_key or "").strip()
    if not normalized_key:
        return 0
    alias = using or getattr(getattr(organization, "_state", None), "db", None)
    with bound_organization_leg(organization, using=alias):
        return (
            AlertEvent.objects.using(alias)
            .filter(
                organization=organization,
                dedupe_key=normalized_key,
            )
            .exclude(status=AlertEvent.Status.RESOLVED)
            .update(
                status=AlertEvent.Status.RESOLVED,
                resolved_at=resolved_at,
            )
        )


def open_alert_event(
    *,
    organization: Any,
    category: str,
    payload_filters: Mapping[str, Any] | None = None,
    run: Any = None,
    provider_key: str = "",
) -> AlertEvent | None:
    """Return one open alert matching category plus payload filters."""

    with bound_organization_leg(organization):
        return _matching_open_alert(
            organization=organization,
            category=category,
            payload_filters=payload_filters,
            run=run,
            provider_key=provider_key,
        )


def _matching_open_alert(
    *,
    organization: Any,
    category: str,
    payload_filters: Mapping[str, Any] | None,
    run: Any,
    provider_key: str,
) -> AlertEvent | None:
    query = AlertEvent.objects.filter(
        organization=organization,
        category=category,
        status=AlertEvent.Status.OPEN,
    )
    if run is not None:
        query = query.filter(run=run)
    if provider_key:
        query = query.filter(provider_key=provider_key)
    for key, value in dict(payload_filters or {}).items():
        query = query.filter(**{f"payload__{key}": value})
    return query.first()


def open_alert_events(
    *,
    organization: Any,
    category: str,
    provider_key: str = "",
) -> list[AlertEvent]:
    """Return open alerts for category/provider matching."""

    query = AlertEvent.objects.filter(
        organization=organization,
        category=category,
        status=AlertEvent.Status.OPEN,
    )
    if provider_key:
        query = query.filter(provider_key=provider_key)
    return list(query.order_by("-created_at"))


def record_scheduled_sweep_run(
    *,
    organization: Any,
    sweep_key: str,
    status: str,
    completed_at: Any,
    summary: Mapping[str, Any],
) -> ScheduledSweepRun:
    """Upsert a scheduled sweep completion row."""

    run, _ = ScheduledSweepRun.objects.update_or_create(
        organization=organization,
        sweep_key=sweep_key,
        defaults={
            "status": status,
            "completed_at": completed_at,
            "summary": dict(summary),
        },
    )
    return run


def completed_scheduled_sweep_status() -> str:
    """Return the status used for successful scheduled sweep completion."""

    return str(ScheduledSweepRun.Status.COMPLETED)


def scheduled_sweep_run_is_stale(
    *,
    run: Any,
    stale_cutoff: Any,
) -> bool:
    """Return whether a scheduled sweep run should be considered stale."""

    return (
        run is None
        or run.status != ScheduledSweepRun.Status.COMPLETED
        or run.completed_at < stale_cutoff
    )


def resolve_scheduled_sweep_stale_alerts(
    *,
    organization: Any,
    sweep_key: str,
    resolved_at: Any,
) -> int:
    """Resolve open stale-sweep alerts for one sweep key."""

    return AlertEvent.objects.filter(
        organization=organization,
        category="system",
        status=AlertEvent.Status.OPEN,
        payload__finding_type="scheduled_sweep_stale",
        payload__sweep_key=sweep_key,
    ).update(status=AlertEvent.Status.RESOLVED, resolved_at=resolved_at)


def active_alert_route_for_channel(
    *,
    alert: AlertEvent,
    contract_key: str,
    channel: str,
) -> AlertRoute | None:
    """Return the active route that can carry one alert channel."""

    routes = AlertRoute.objects.filter(
        organization=alert.organization,
        channel=channel,
        status=AlertRoute.Status.ACTIVE,
    )
    if contract_key:
        routes = routes.filter(Q(contract_key=contract_key) | Q(contract_key=""))
    else:
        routes = routes.filter(contract_key="")
    if alert.engine_key:
        for route in routes.order_by("-contract_key", "created_at"):
            engines = route.engines or []
            if not engines or alert.engine_key in {str(engine) for engine in engines}:
                return route
        return None
    return routes.order_by("-contract_key", "created_at").first()


def allowed_alert_delivery_channels() -> set[str]:
    """Return route channel keys supported by AlertRoute."""

    return {str(choice[0]) for choice in AlertRoute.Channel.choices}


def queued_alert_delivery_status() -> str:
    """Return the status used for queued alert deliveries."""

    return str(AlertDelivery.Status.QUEUED)


def unhealthy_alert_delivery_statuses() -> set[str]:
    """Return delivery statuses that should raise health alerts."""

    return {
        str(AlertDelivery.Status.BLOCKED),
        str(AlertDelivery.Status.FAILED),
    }


def alert_delivery_state_from_status_counts(
    status_counts: Mapping[str, int],
    *,
    fallback: str = "unplanned",
) -> str:
    """Collapse delivery status counts into the summary state priority."""

    if not status_counts:
        return fallback
    for status in (
        AlertDelivery.Status.QUEUED,
        AlertDelivery.Status.PENDING_NO_SEND,
        AlertDelivery.Status.BLOCKED,
        AlertDelivery.Status.FAILED,
        AlertDelivery.Status.SENT,
    ):
        if status in status_counts:
            return str(status)
    return str(sorted(status_counts)[0])


def upsert_alert_delivery(
    *,
    idempotency_key: str,
    defaults: Mapping[str, Any],
    using: str | None = None,
) -> AlertDelivery:
    """Create or update an alert delivery row."""

    # ``AlertDelivery`` is organization-scoped and ``defaults`` carries the
    # organization, so the leg is taken from it: without one the scoped manager
    # cannot see an existing row and the insert collides on the idempotency key.
    organization = dict(defaults).get("organization")
    if organization is not None:
        with bound_organization_leg(organization, using=using):
            delivery, _ = AlertDelivery.objects.using(using).update_or_create(
                idempotency_key=idempotency_key,
                defaults=dict(defaults),
            )
            return delivery
    raise ValueError(
        "upsert_alert_delivery requires the delivery's organization in defaults: a "
        "delivery row is organization-scoped, and an unbound upsert cannot see the "
        "row it must update"
    )


def alert_delivery_counts(
    *,
    organization: Any,
    alert: AlertEvent,
    channels: list[str],
) -> dict[str, int]:
    """Return delivery counts for one alert materialization."""

    deliveries = AlertDelivery.objects.filter(
        organization=organization,
        alert_event=alert,
        channel__in=channels,
    )
    return {
        "planned": deliveries.count(),
        "suppressed": deliveries.filter(status=AlertDelivery.Status.PENDING_NO_SEND).count(),
        "pending": deliveries.filter(status=AlertDelivery.Status.QUEUED).count(),
    }
