"""Rebuild ONE organization's knowledge graph snapshot on demand.

Staging operations command for the Ruling 3 fix (operational outcomes are
evidence, not knowledge). Until the nightly
``organization_knowledge.run_graph_snapshot_for_organization`` build runs, the
materialized ``KnowledgeGraphNode`` / ``KnowledgeGraphEdge`` rows of snapshots
built before that ruling still carry the excluded outcome pages. This command
rebuilds exactly one organization's snapshot immediately so the change is
visible without waiting a day.

Default mode is PLAN: it prints a JSON receipt describing the current snapshot
(node and edge counts by kind) and how many otherwise-eligible projections the
Ruling 3 rule now excludes, and it writes nothing. ``--apply`` builds a fresh
snapshot through ``build_snapshot`` under a system-principal request context
carrying the WRITE permission scope.

The build runs with ``as_of=timezone.now()`` and refuses a UTC day-boundary
("midnight") instant: that is the nightly job's cached-replay shape, which
returns the day's already-recorded build and rebuilds nothing. The receipt
records that guard.

Single organization only, by construction: ``--org-id`` is required and must be
one canonical lowercase organization UUID. There is deliberately no
``--all-orgs``, no slug selector and no generic dispatch.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone as dt_timezone
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Exists, OuterRef
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import clear_current_organization, set_current_organization_id
from tenancy.rls import tenant_database_unit_if_unbound
from users.models import Organization

from organization_knowledge.effect_ledger import (
    NON_KNOWLEDGE_CLAIM_TYPES,
    OPERATIONAL_OUTCOME_CLAIM_TYPES,
)
from organization_knowledge.graph_snapshot import build_snapshot, latest_ready_snapshot
from organization_knowledge.models import (
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRevision,
    KnowledgeGraphEdge,
    KnowledgeGraphNode,
)
from organization_knowledge.services import (
    KnowledgeRequestContext,
    READ_PERMISSION,
    WRITE_PERMISSION,
)

SCHEMA_VERSION = "stg_ops.rebuild_knowledge_snapshot.v1"
SYSTEM_ACTOR_ID = "system:stg-ops-rebuild-knowledge-snapshot"
#: Canonical lowercase UUID text. ``uuid.UUID`` alone accepts uppercase, braces
#: and hex without dashes; the command must take exactly one canonical id so an
#: operator typo can never select an unexpected organization.
ORG_ID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

MIDNIGHT_GUARD_REASON = (
    "a UTC day-boundary (midnight) as_of is the nightly build's cached-replay "
    "shape: it replays the day's recorded build and rebuilds nothing, so this "
    "command builds with a non-midnight as_of of timezone.now()"
)


class RebuildKnowledgeSnapshotCommandError(CommandError):
    """Typed refusal or failure; exits non-zero with a machine-readable ``code``."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def _resolve_as_of() -> datetime:
    """The build instant: now, never a UTC day boundary (see the guard below)."""

    return timezone.now()


def _assert_non_midnight_as_of(as_of: datetime) -> None:
    """Refuse the UTC day boundary, which would replay a cached build."""

    utc = as_of.astimezone(dt_timezone.utc)
    if utc == utc.replace(hour=0, minute=0, second=0, microsecond=0):
        raise RebuildKnowledgeSnapshotCommandError(
            f"refusing midnight as_of {as_of.isoformat()}: {MIDNIGHT_GUARD_REASON}",
            code="midnight_as_of",
        )


def _snapshot_shape(
    *,
    organization_id: uuid.UUID,
    snapshot: Any,
    using: str,
) -> dict[str, Any] | None:
    """Current snapshot with node and edge counts by kind, counted from rows."""

    if snapshot is None:
        return None
    nodes_by_kind = {
        row["node_kind"]: int(row["count"])
        for row in KnowledgeGraphNode.objects.using(using)
        .filter(organization_id=organization_id, snapshot_id=snapshot.id)
        .values("node_kind")
        .annotate(count=Count("id"))
        .order_by("node_kind")
    }
    edges_by_relationship_type = {
        row["relationship_type"]: int(row["count"])
        for row in KnowledgeGraphEdge.objects.using(using)
        .filter(organization_id=organization_id, snapshot_id=snapshot.id)
        .values("relationship_type")
        .annotate(count=Count("id"))
        .order_by("relationship_type")
    }
    return {
        "snapshot_id": str(snapshot.id),
        "snapshot_day": snapshot.snapshot_day.isoformat(),
        "status": snapshot.status,
        "node_count": sum(nodes_by_kind.values()),
        "edge_count": sum(edges_by_relationship_type.values()),
        "nodes_by_kind": nodes_by_kind,
        "edges_by_relationship_type": edges_by_relationship_type,
    }


def _excluded_projections(
    *,
    organization_id: uuid.UUID,
    using: str,
) -> dict[str, Any]:
    """Count the eligible projections the knowledge-admission rules drop.

    Mirrors ``graph_snapshot._eligible_projections`` (the admission authority):
    an active projection with a current, non-invalidated revision, except this
    query counts the projections excluded by claim type instead of dropping
    them, grouped by claim type. Ruling 3 (operational outcome claim types) is
    the headline number; Ruling 2 (governed-action effect records) is reported
    alongside it so the two exclusions can never be confused.
    """

    non_knowledge_revision_ids = (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=organization_id,
            claim_type__in=sorted(NON_KNOWLEDGE_CLAIM_TYPES),
        )
        .values("id")
    )
    invalidated_revision_ids = (
        AcceptedKnowledgeInvalidation.objects.using(using)
        .filter(organization_id=organization_id)
        .values("revision_id")
    )
    current_revision = (
        AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=organization_id,
            projection_id=OuterRef("pk"),
            id=OuterRef("current_revision_id"),
        )
        .exclude(id__in=invalidated_revision_ids)
    )
    excluded_projection_ids = (
        AcceptedKnowledgeProjection.objects.using(using)
        .filter(
            organization_id=organization_id,
            status=AcceptedKnowledgeProjection.Status.ACTIVE,
            current_revision_id__isnull=False,
        )
        .filter(Exists(current_revision))
        .filter(current_revision_id__in=non_knowledge_revision_ids)
        .values("current_revision_id")
    )
    by_claim_type = {
        row["claim_type"]: int(row["count"])
        for row in AcceptedKnowledgeRevision.objects.using(using)
        .filter(
            organization_id=organization_id,
            claim_type__in=sorted(NON_KNOWLEDGE_CLAIM_TYPES),
            id__in=excluded_projection_ids,
        )
        .values("claim_type")
        .annotate(count=Count("id"))
        .order_by("claim_type")
    }
    return {
        "ruling3_total": sum(
            count
            for claim_type, count in by_claim_type.items()
            if claim_type in OPERATIONAL_OUTCOME_CLAIM_TYPES
        ),
        "non_knowledge_total": sum(by_claim_type.values()),
        "by_claim_type": by_claim_type,
        "note": (
            "eligible projections excluded from every snapshot rebuild: Ruling "
            "3 operational outcome claim types (ruling3_total) plus Ruling 2 "
            "governed-action effect records (non_knowledge_total)"
        ),
    }


class Command(BaseCommand):
    help = (
        "Rebuild one organization's knowledge graph snapshot (plan by default; "
        "--apply builds). Single organization only: --org-id must be one "
        "canonical lowercase organization UUID."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--org-id",
            required=True,
            help="The one organization to act on (canonical lowercase UUID; required).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help=(
                "Build a fresh snapshot now with a non-midnight as_of of "
                "timezone.now(). Without it the command plans and writes nothing."
            ),
        )

    def handle(self, *args, **options):
        organization = self._resolve_organization(options["org_id"])
        apply_changes = bool(options["apply"])
        using = current_tenant_db_alias()
        set_current_organization_id(organization.id)
        try:
            if apply_changes:
                receipt = self._apply(organization=organization, using=using)
            else:
                receipt = self._plan(organization=organization, using=using)
        finally:
            clear_current_organization()
        self.stdout.write(json.dumps(receipt, sort_keys=True))

    @staticmethod
    def _resolve_organization(raw: Any) -> Organization:
        value = str(raw or "").strip()
        if not ORG_ID_PATTERN.fullmatch(value):
            raise RebuildKnowledgeSnapshotCommandError(
                "--org-id must be exactly one canonical lowercase organization UUID",
                code="invalid_org_id",
            )
        organization = Organization.objects.filter(id=uuid.UUID(value)).first()
        if organization is None:
            raise RebuildKnowledgeSnapshotCommandError(
                f"organization {value} does not exist",
                code="unknown_organization",
            )
        return organization

    @staticmethod
    def _context(organization: Organization, *, write: bool) -> KnowledgeRequestContext:
        return KnowledgeRequestContext.from_system_principal(
            organization=organization,
            actor_id=SYSTEM_ACTOR_ID,
            permission_scope=(WRITE_PERMISSION,) if write else (READ_PERMISSION,),
            purpose="Rebuild one organization's knowledge graph snapshot on demand.",
            request_id=f"{SYSTEM_ACTOR_ID}:{organization.id}:{uuid.uuid4()}",
            system_actor_reason=(
                "A staging operator invoked the single-organization snapshot "
                "rebuild command."
            ),
        )

    def _state(self, *, organization: Organization, using: str) -> dict[str, Any]:
        snapshot = latest_ready_snapshot(self._context(organization, write=False))
        # The two count reads below are this command's own, and they run after
        # the service's bound transaction has ended. Bind the one named
        # organization for them: unbound, row-level security returns no rows
        # and the org-read tripwire refuses the statement. The unit is short
        # and closes before any build, so build_snapshot keeps its own
        # separately committed transactions.
        with tenant_database_unit_if_unbound(str(organization.id), using=using):
            return {
                "snapshot": _snapshot_shape(
                    organization_id=organization.id, snapshot=snapshot, using=using
                ),
                "excluded_projections": _excluded_projections(
                    organization_id=organization.id, using=using
                ),
            }

    def _plan(self, *, organization: Organization, using: str) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "command": "rebuild_knowledge_snapshot",
            "organization_id": str(organization.id),
            "mode": "plan",
            "writes": False,
            "as_of": None,
            "as_of_guard": None,
            "before": self._state(organization=organization, using=using),
            "after": None,
        }

    def _apply(self, *, organization: Organization, using: str) -> dict[str, Any]:
        as_of = _resolve_as_of()
        _assert_non_midnight_as_of(as_of)
        before = self._state(organization=organization, using=using)
        context = self._context(organization, write=True)
        try:
            result = build_snapshot(context, as_of=as_of)
        except Exception as exc:
            raise RebuildKnowledgeSnapshotCommandError(
                f"knowledge graph snapshot rebuild failed: {type(exc).__name__}: {exc}",
                code="build_failed",
            ) from exc
        after = self._state(organization=organization, using=using)
        after["replaced_snapshot_id"] = result.get("replaced_snapshot_id")
        after["build_receipt"] = result.get("receipt")
        return {
            "schema_version": SCHEMA_VERSION,
            "command": "rebuild_knowledge_snapshot",
            "organization_id": str(organization.id),
            "mode": "apply",
            "writes": True,
            "as_of": as_of.isoformat(),
            "as_of_guard": {
                "midnight_as_of_refused": True,
                "as_of_is_midnight": False,
                "reason": MIDNIGHT_GUARD_REASON,
            },
            "before": before,
            "after": after,
        }
