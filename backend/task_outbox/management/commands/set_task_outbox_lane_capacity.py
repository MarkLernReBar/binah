"""Set or clear one organization's task-outbox lane capacity override.

Writes ``Organization.settings["task_outbox"]["lane_capacity"]``, which
``task_outbox.lane_capacity.lane_capacity_for`` reads in the beat sweeper and
the ready-queue publisher. The value is validated before the row is touched, so
a refused value leaves the organization unchanged.

THE ORGANIZATION IS ALWAYS AN ARGUMENT. No tenant slug or identifier appears
in this module.

Examples::

    manage.py set_task_outbox_lane_capacity --organization <uuid> \\
        --lane heavy-render --capacity 2
    manage.py set_task_outbox_lane_capacity --organization <uuid> \\
        --lane heavy-render --clear
    manage.py set_task_outbox_lane_capacity --organization <uuid> --show
"""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from task_outbox.contracts import WorkLane
from task_outbox.lane_capacity import (
    LANE_CAPACITY,
    OVERRIDABLE_LANES,
    OVERRIDE_KEY,
    SETTINGS_KEY,
    LaneCapacityConfigurationError,
    lane_capacity_for,
    stored_lane_capacity_overrides,
    validate_lane_capacity_overrides,
)
from tenancy.connection_manager import current_tenant_db_alias
from users.models import Organization


class Command(BaseCommand):
    help = "Set, clear or show one organization's task-outbox lane capacity override."

    def add_arguments(self, parser):
        parser.add_argument("--organization", required=True, help="Organization id.")
        parser.add_argument(
            "--lane",
            # Every lane is a valid --clear target, so a hand-written entry for a
            # lane that refuses overrides can be removed; --capacity for such a
            # lane is refused by the validator.
            choices=sorted(lane.value for lane in WorkLane),
            help=f"Lane to override (accepts --capacity: "
            f"{', '.join(sorted(lane.value for lane in OVERRIDABLE_LANES))}).",
        )
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument("--capacity", type=int, help="Capacity to set for --lane.")
        action.add_argument(
            "--clear", action="store_true", help="Remove the override for --lane."
        )
        action.add_argument(
            "--show", action="store_true", help="Print the effective capacity of every lane."
        )

    def handle(self, *args, **options):
        organization = self._organization(options["organization"])
        if options["show"]:
            self._show(organization)
            return
        lane = options.get("lane")
        if not lane:
            raise CommandError("--lane is required with --capacity or --clear")

        # VALIDATE THE REQUESTED VALUE BEFORE TOUCHING THE ROW, so a refused
        # value leaves the organization unchanged.
        if not options["clear"]:
            try:
                validate_lane_capacity_overrides({lane: options["capacity"]})
            except LaneCapacityConfigurationError as exc:
                raise CommandError(str(exc)) from exc

        # BIND THE TRANSACTION EXPLICITLY. `transaction.atomic()` without an
        # alias binds `default` whatever the routers say, while the write follows
        # the router. Same idiom as set_lane_disposition_action_sets. The row is
        # LOCKED and re-read inside the transaction, so a concurrent write to
        # another settings key is merged, not lost.
        with transaction.atomic(using=current_tenant_db_alias()):
            organization = Organization.objects.select_for_update().get(pk=organization.pk)
            overrides, dropped = _valid_stored_overrides(organization)
            if options["clear"]:
                overrides.pop(lane, None)
            else:
                overrides[lane] = options["capacity"]
            settings = dict(organization.settings or {})
            namespace = dict(settings.get(SETTINGS_KEY) or {})
            if overrides:
                namespace[OVERRIDE_KEY] = overrides
            else:
                namespace.pop(OVERRIDE_KEY, None)
            if namespace:
                settings[SETTINGS_KEY] = namespace
            else:
                settings.pop(SETTINGS_KEY, None)
            organization.settings = settings
            # ``updated_at`` is auto_now; Django runs auto_now only for fields
            # named in update_fields.
            organization.save(update_fields=["settings", "updated_at"])

        # A stored entry the resolver already ignores (unknown lane, a lane that
        # does not accept an override, a value out of range) is removed on write
        # and reported, so the command can always repair a hand-edited value.
        for key in dropped:
            self.stderr.write(f"removed invalid stored override {key!r}")
        self._show(organization)

    def _organization(self, organization_id):
        try:
            return Organization.objects.get(id=organization_id)
        # ``UUIDField.to_python`` raises ValidationError (not a ValueError) for a
        # malformed id.
        except (Organization.DoesNotExist, ValidationError, ValueError, TypeError) as exc:
            raise CommandError(f"organization {organization_id!r} was not found") from exc

    def _show(self, organization):
        for lane in LANE_CAPACITY:
            self.stdout.write(
                f"{organization.id} {lane.value} capacity={lane_capacity_for(organization, lane)}"
                f" default={LANE_CAPACITY[lane]}"
            )


def _valid_stored_overrides(organization):
    """Return (valid stored overrides, keys of the invalid entries dropped)."""

    valid: dict[str, int] = {}
    dropped: list[str] = []
    for key, value in stored_lane_capacity_overrides(organization).items():
        try:
            valid.update(validate_lane_capacity_overrides({key: value}))
        except LaneCapacityConfigurationError:
            dropped.append(key)
    return valid, dropped
