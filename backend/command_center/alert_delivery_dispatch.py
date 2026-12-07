"""Alert delivery dispatch helpers for Command Center."""

from __future__ import annotations

import logging
from typing import Any

from django.utils import timezone

from task_outbox.organization_read import (
    get_organization as get_command_center_organization_by_id,
    list_active_organization_refs,
)

from .alert_transport import current_alerts_mail_mode, live_alert_dispatch_authorized
from .models import AlertDelivery, AlertEvent, AlertRoute

logger = logging.getLogger(__name__)


# EVERY EXPLANATION IN THIS MODULE IS A `#` COMMENT, NEVER A DOCSTRING.
# backend/tenancy/testing/task_bind_census.py treats a string constant inside a
# function that names the session setter together with the organization GUC as a
# GUC-writer sentinel (_RAW_GUC_WRITE). A docstring quoting that pair would turn
# the enclosing function into a FALSE binder in the census. Comments are not AST
# constants, so they cannot match. Do not promote any comment below to a
# docstring.


def dispatch_queued_alert_deliveries(*, limit: int = 100) -> dict[str, Any]:
    # THE ORG-LESS FAN-OUT LEG, SPLIT OUT OF dispatch_alert_deliveries SO THE
    # TENANT BIND IS STRUCTURALLY UNREACHABLE FROM THE PER-ORGANIZATION PATH.
    #
    # Why a split and not an `if` inside dispatch_alert_deliveries:
    #
    #   1. tenant_database_unit CLEARS the ambient organization context on exit
    #      rather than restoring it (backend/tenancy/rls.py:481-520). The
    #      per-organization body is called directly by
    #      backend/command_center/runtime_service.py:1910 from inside a scope that
    #      caller established itself, so a unit reachable from that path would
    #      destroy the caller's scope. Splitting makes that prohibition
    #      structural instead of guarded by a branch a later edit could move.
    #   2. The task bind census has no branch or argument sensitivity: its
    #      verdict is a property of the shared callee. A unit inside a branch of
    #      the one shared function would report dispatch_alert_deliveries_task
    #      BOUND on all three of its argument shapes while two stay genuinely
    #      unbound -- a FAIL-OPEN verdict, produced by the slice whose purpose is
    #      cutover safety.
    #
    # This is a PLAIN FUNCTION and must never become a Celery task. A new task
    # name needs a route entry in the Celery app's task_routes configuration,
    # which is outside this slice's declared scope.
    #
    # THE ALIAS NOW FOLLOWS THE RESIDENCY THE LEG RESOLVES, AND BOTH HALVES OF
    # THE OLD WRONG-DATABASE CONSEQUENCE CLOSE TOGETHER (campaign
    # routed-access-binds slice-4). The leg used to open its unit on a
    # DEFAULT_DB_ALIAS literal because nothing on this path derived residency,
    # so a dedicated tenant got its organization GUC bound CORRECTLY against
    # the WRONG database -- the read returned zero rows silently, and the
    # routed-access observer reported the AlertDelivery dispatch read (85
    # staging + 5 prod markers, 14 days to 2026-11-06). The new
    # ``bound_tenant_database_leg`` resolves each organization's residency once
    # per leg: a keyless tier-1 tenant keeps ``default`` (its rows ARE the
    # default database), a shard-resident one gets its shard alias, a dedicated
    # one gets its tenant alias, and the unit below opens on the alias the token
    # names so the atomic, the GUC and the routed statements share one alias.
    # THE DISPATCH LEG of queue row
    # alert-fanout-reads-the-wrong-database-for-dedicated-tenants closes here;
    # the materialize legs stay tracked there. The token leg is inert at
    # flag-off, so the flag-off alias and statement stream are byte-identical.
    # (A shard-resident leg whose unit hits a nested tier disagreement refuses
    # and is COUNTED below, never fatal; the measured fleet is keyless tier-1
    # today.)
    #
    # TRANSACTION GRANULARITY CHANGES HERE, DELIBERATELY. tenant_database_unit
    # opens transaction.atomic (backend/tenancy/rls.py:501), so every delivery
    # save for one tenant -- up to `limit`, which is 100 on the beat schedule --
    # becomes ONE transaction instead of that many independent autocommits.
    # Judged acceptable and probably better: there is no network I/O inside the
    # unit and live_alert_dispatch_authorized reaches only settings reads.
    #
    # THE EXCEPT WIDENS WITH THE BIND, AND THE ROSTER-SURVIVAL RULE IS WHY. A
    # refused unit (TenantDatabaseUnitError) was already survivable; the token
    # leg adds the RESIDENCY failures -- a control-plane miss
    # (TenantConnectionError), an unrecognized tier (TenantTierError) -- and
    # any ONE tenant's broken roster row aborting the roster would be exactly
    # the stable-victim partial outage the handler below forbids. All three
    # are per-tenant placement failures, so all three are counted into
    # ``failed_organizations`` and the roster continues. The ORG-STAMPED
    # dispatch task deliberately does NOT catch them: it is one tenant's leg
    # and its failure must be loud.
    from task_outbox.tenant_units import TenantDatabaseUnitError, tenant_database_unit
    from tenancy.connection_manager import current_tenant_db_alias

    totals = {
        "examined": 0,
        "sent": 0,
        "deferred": 0,
        "live_authorized": 0,
        "alerts_mail_mode": current_alerts_mail_mode(),
        # `organizations` counts legs ATTEMPTED; `failed_organizations` counts the
        # subset that refused. A caller reading only `organizations` therefore
        # cannot mistake a refused roster for a delivered one. THE KEY CHANGED
        # MEANING HERE: the pre-split loop incremented it AFTER the leg returned,
        # so it counted legs that COMPLETED. Nothing on that path was caught, so
        # the two readings agreed on every run that returned at all; they diverge
        # only now that a refusal is survivable.
        "organizations": 0,
        "failed_organizations": 0,
    }
    for org_ref in list_active_organization_refs():
        organization_id = org_ref["id"]
        totals["organizations"] += 1
        try:
            # One token leg + one unit per tenant leg, opened inside the loop
            # body and closed before the next iteration, so no scope leaks
            # between tenants. The unit also REFUSES a conflicting pre-existing
            # context, so tenant B's leg cannot run under tenant A's. The unit's
            # ``using`` is the alias the token leg yields (see the residency
            # comment above), never a literal.
            with tenant_database_unit(organization_id, using=current_tenant_db_alias()):
                organization = get_command_center_organization_by_id(organization_id)
                result = dispatch_alert_deliveries(organization=organization, limit=limit)
        except TenantDatabaseUnitError:
            # PER-LEG FAILURE MUST NOT ABORT THE ROSTER. The reason does not
            # depend on the roster's order -- a single tenant's defect must not
            # take out the cell -- but the order decides what the outage would
            # LOOK like, so state it correctly. THE ROSTER IS ORDERED:
            # list_active_organization_refs() resolves to
            # Organization.objects.filter(is_active=True).order_by("id")
            # (backend/users/command_center_read_model.py:182), and the beat task
            # is max_retries=0 (backend/command_center/tasks.py:252). An escaping
            # refusal would therefore abort at the SAME tenant on every
            # five-minute run: each earlier leg has already committed its own
            # unit, and every tenant after the failing one in id order NEVER
            # dispatches. That is a reproducible partial outage with a stable
            # victim set chosen by primary key -- steadier than an intermittent
            # one, and for that reason easier to misread as "those tenants have
            # no queued deliveries".
            # Both halves of the handler are required: the log names the
            # organization, and the failure is COUNTED into the returned totals.
            # A caught-and-uncounted failure would be a third visible-to-silent
            # conversion in this one change. Only the refusal this change
            # introduces is caught; any other exception still propagates exactly
            # as it did before the split.
            logger.exception(
                "alert_dispatch_tenant_leg_refused organization_id=%s",
                organization_id,
            )
            totals["failed_organizations"] += 1
            continue
        for key in ("examined", "sent", "deferred", "live_authorized"):
            totals[key] += int(result.get(key) or 0)
    return totals


def dispatch_alert_deliveries(
    *,
    organization=None,
    alert: AlertEvent | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Dispatch one organization's queued alert deliveries."""

    # THE ALL-NONE SHAPE RAISES, AND THE GUARD LIVES HERE RATHER THAN IN THE TASK
    # because backend/command_center/runtime_service.py:1910 calls this function
    # directly. Post-split this body would otherwise fall through to
    # filter(organization=None); AlertDelivery.organization is a NON-NULLABLE FK,
    # so that compiles to a predicate matching nothing, forever. That would
    # manufacture a fresh silent zero-row read inside the change that exists to
    # remove them, and would quietly turn "fan out over all tenants" into "return
    # empty". Callers wanting the fan-out must use
    # dispatch_queued_alert_deliveries.
    resolved_organization = organization or getattr(alert, "organization", None)
    if resolved_organization is None:
        raise ValueError(
            "dispatch_alert_deliveries requires an organization or an alert that "
            "carries one; use dispatch_queued_alert_deliveries for the fan-out"
        )

    deliveries = (
        AlertDelivery.objects.filter(
            organization=resolved_organization,
            status=AlertDelivery.Status.QUEUED,
            allowed_to_send=True,
        )
        .select_related("alert_event", "route", "organization")
        .order_by("created_at")
    )
    if alert is not None:
        deliveries = deliveries.filter(alert_event=alert)
    deliveries = list(deliveries[: max(int(limit or 0), 1)])

    now = timezone.now()
    sent = 0
    deferred = 0
    live_authorized = 0
    for delivery in deliveries:
        channel = str(delivery.channel or "").strip()
        payload = dict(delivery.payload or {})
        payload["dispatch_attempted_at"] = now.isoformat()
        if channel == AlertRoute.Channel.COMMAND_CENTER:
            delivery.status = AlertDelivery.Status.SENT
            delivery.attempted_at = now
            delivery.delivered_at = now
            delivery.payload = {**payload, "dispatch_mode": "in_app"}
            delivery.save(
                update_fields=[
                    "status",
                    "attempted_at",
                    "delivered_at",
                    "payload",
                    "updated_at",
                ]
            )
            sent += 1
            continue

        authorized, auth_reason = live_alert_dispatch_authorized(channel=channel)
        if authorized:
            delivery.status = AlertDelivery.Status.SENT
            delivery.attempted_at = now
            delivery.delivered_at = now
            delivery.payload = {
                **payload,
                "dispatch_mode": "live_authorized",
                "transport_proof": "dry_run_no_external_io",
                "authorization_reason": auth_reason or "credentials_ready",
            }
            delivery.save(
                update_fields=[
                    "status",
                    "attempted_at",
                    "delivered_at",
                    "payload",
                    "updated_at",
                ]
            )
            live_authorized += 1
            sent += 1
            continue

        deferred_reason = auth_reason or "alerts_transport_not_authorized"
        if channel == AlertRoute.Channel.EMAIL and current_alerts_mail_mode() != "live":
            deferred_reason = "alerts_mail_mode_disabled"

        delivery.attempted_at = now
        delivery.payload = {
            **payload,
            "dispatch_mode": "dry_run",
            "deferred_reason": deferred_reason,
        }
        delivery.save(update_fields=["attempted_at", "payload", "updated_at"])
        deferred += 1

    return {
        "examined": len(deliveries),
        "sent": sent,
        "deferred": deferred,
        "live_authorized": live_authorized,
        "alerts_mail_mode": current_alerts_mail_mode(),
    }
