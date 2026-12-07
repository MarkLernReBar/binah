from __future__ import annotations

from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from .models import AlertRoute

ALLOWED_ALERTS_MAIL_MODES = {"disabled", "live"}


def normalize_alerts_mail_mode(value: str) -> str:
    mode = str(value or "").strip().lower() or "disabled"
    if mode not in ALLOWED_ALERTS_MAIL_MODES:
        raise ImproperlyConfigured(
            "Invalid ALERTS_MAIL_MODE. Expected one of: disabled | live " f"(got {value!r})."
        )
    return mode


def current_alerts_mail_mode() -> str:
    return normalize_alerts_mail_mode(str(getattr(settings, "ALERTS_MAIL_MODE", "disabled")))


def parse_slack_channel_allowlist(raw: str | None = None) -> frozenset[str]:
    value = (
        raw
        if raw is not None
        else str(getattr(settings, "ALERTS_SLACK_CHANNEL_ALLOWLIST", "") or "")
    )
    entries = {
        item.strip() for item in value.replace(";", ",").split(",") if str(item or "").strip()
    }
    return frozenset(entries)


def parse_alert_email_allowlist(raw: str | None = None) -> frozenset[str]:
    value = raw if raw is not None else str(getattr(settings, "ALERTS_EMAIL_ALLOWLIST", "") or "")
    entries = {
        item.strip().lower()
        for item in value.replace(";", ",").split(",")
        if str(item or "").strip()
    }
    return frozenset(entries)


def _alerts_mail_credentials_ready() -> tuple[bool, str]:
    mode = current_alerts_mail_mode()
    if mode != "live":
        return False, "alerts_mail_mode_disabled"
    missing: list[str] = []
    if not str(getattr(settings, "ALERTS_MAILGUN_API_KEY", "") or "").strip():
        missing.append("ALERTS_MAILGUN_API_KEY")
    if not str(getattr(settings, "ALERTS_MAILGUN_DOMAIN", "") or "").strip():
        missing.append("ALERTS_MAILGUN_DOMAIN")
    if not str(getattr(settings, "ALERTS_MAIL_FROM_EMAIL", "") or "").strip():
        missing.append("ALERTS_MAIL_FROM_EMAIL")
    if missing:
        return False, "alerts_mail_credentials_missing"
    return True, ""


def _slack_transport_ready() -> tuple[bool, str]:
    if not str(getattr(settings, "SLACK_BOT_TOKEN", "") or "").strip():
        return False, "slack_bot_token_missing"
    if not parse_slack_channel_allowlist():
        return False, "alerts_slack_allowlist_missing"
    return True, ""


def validate_alert_route_target(*, channel: str, target_ref: str) -> tuple[bool, str]:
    normalized_channel = str(channel or "").strip()
    target = str(target_ref or "").strip()
    if normalized_channel == AlertRoute.Channel.COMMAND_CENTER:
        return True, ""
    if not target:
        return False, "alert_route_target_missing"
    if normalized_channel == AlertRoute.Channel.EMAIL:
        allowlist = parse_alert_email_allowlist()
        if not allowlist:
            return False, "alerts_email_allowlist_missing"
        if target.lower() not in allowlist:
            return False, "alert_route_target_not_allowlisted"
        return True, ""
    if normalized_channel == AlertRoute.Channel.SLACK:
        allowlist = parse_slack_channel_allowlist()
        if not allowlist:
            return False, "alerts_slack_allowlist_missing"
        if target not in allowlist:
            return False, "alert_route_target_not_allowlisted"
        return True, ""
    return False, "alert_route_channel_unsupported"


def resolve_alert_delivery_authorization(
    *,
    channel: str,
    route: AlertRoute | None,
    preferences_allowed_to_send: bool,
) -> tuple[str, bool, str]:
    from .models import AlertDelivery

    normalized_channel = str(channel or "").strip()
    if not preferences_allowed_to_send:
        return AlertDelivery.Status.PENDING_NO_SEND, False, "delivery_connector_not_authorized"
    if normalized_channel == AlertRoute.Channel.COMMAND_CENTER:
        return AlertDelivery.Status.QUEUED, True, ""
    if route is None:
        return AlertDelivery.Status.PENDING_NO_SEND, False, "alert_route_missing"
    if route.status != AlertRoute.Status.ACTIVE:
        return AlertDelivery.Status.PENDING_NO_SEND, False, "alert_route_not_active"
    target_ok, target_reason = validate_alert_route_target(
        channel=normalized_channel,
        target_ref=route.target_ref,
    )
    if not target_ok:
        return AlertDelivery.Status.BLOCKED, False, target_reason
    if normalized_channel == AlertRoute.Channel.EMAIL:
        ready, reason = _alerts_mail_credentials_ready()
        if not ready:
            return AlertDelivery.Status.PENDING_NO_SEND, False, reason
    if normalized_channel == AlertRoute.Channel.SLACK:
        ready, reason = _slack_transport_ready()
        if not ready:
            return AlertDelivery.Status.PENDING_NO_SEND, False, reason
    return AlertDelivery.Status.QUEUED, True, ""


def live_alert_dispatch_authorized(*, channel: str) -> tuple[bool, str]:
    normalized_channel = str(channel or "").strip()
    if normalized_channel == AlertRoute.Channel.COMMAND_CENTER:
        return True, ""
    if normalized_channel == AlertRoute.Channel.EMAIL:
        return _alerts_mail_credentials_ready()
    if normalized_channel == AlertRoute.Channel.SLACK:
        return _slack_transport_ready()
    return False, "alert_route_channel_unsupported"


def build_alert_transport_readiness(*, organization) -> dict[str, Any]:
    routes = list(
        AlertRoute.objects.filter(organization=organization).order_by("channel", "contract_key")
    )
    active_routes = [route for route in routes if route.status == AlertRoute.Status.ACTIVE]
    mail_ready, mail_reason = _alerts_mail_credentials_ready()
    slack_ready, slack_reason = _slack_transport_ready()
    email_allowlist = sorted(parse_alert_email_allowlist())
    slack_allowlist = sorted(parse_slack_channel_allowlist())
    channel_rows: dict[str, dict[str, Any]] = {}
    for channel_key, _label in AlertRoute.Channel.choices:
        if channel_key == AlertRoute.Channel.COMMAND_CENTER:
            channel_rows[channel_key] = {
                "authorized": True,
                "blocked_reason": "",
                "active_routes": len(
                    [route for route in active_routes if route.channel == channel_key]
                ),
            }
            continue
        if channel_key == AlertRoute.Channel.EMAIL:
            channel_rows[channel_key] = {
                "authorized": mail_ready,
                "live_dispatch_authorized": mail_ready,
                "blocked_reason": mail_reason,
                "active_routes": len(
                    [route for route in active_routes if route.channel == channel_key]
                ),
                "allowlist_size": len(email_allowlist),
            }
            continue
        if channel_key == AlertRoute.Channel.SLACK:
            channel_rows[channel_key] = {
                "authorized": slack_ready,
                "live_dispatch_authorized": slack_ready,
                "blocked_reason": slack_reason,
                "active_routes": len(
                    [route for route in active_routes if route.channel == channel_key]
                ),
                "allowlist_size": len(slack_allowlist),
            }
            continue
    invalid_targets = []
    for route in active_routes:
        if route.channel == AlertRoute.Channel.COMMAND_CENTER:
            continue
        ok, reason = validate_alert_route_target(channel=route.channel, target_ref=route.target_ref)
        if not ok:
            invalid_targets.append(
                {
                    "route_id": str(route.id),
                    "channel": route.channel,
                    "contract_key": route.contract_key,
                    "target_ref": route.target_ref,
                    "blocked_reason": reason,
                }
            )
    return {
        "alerts_mail_mode": current_alerts_mail_mode(),
        "channels": channel_rows,
        "route_counts": {
            "total": len(routes),
            "active": len(active_routes),
            "draft": len([route for route in routes if route.status == AlertRoute.Status.DRAFT]),
            "disabled": len(
                [route for route in routes if route.status == AlertRoute.Status.DISABLED]
            ),
        },
        "invalid_active_targets": invalid_targets,
        "allowlists": {
            "email": email_allowlist,
            "slack": slack_allowlist,
        },
    }
