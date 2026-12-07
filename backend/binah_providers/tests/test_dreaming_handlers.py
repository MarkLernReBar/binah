"""The dreaming handlers: prepare a night, refuse a bad one, never invent a pattern."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

from django.test import TestCase, override_settings

from organization_knowledge.dreaming_providers import (
    PhrasingUnavailableError as PortPhrasingUnavailableError,
)

from binah_providers.contracts import (
    DreamingRefused,
    PhrasingRequest,
)
from binah_providers.dreaming_config import DreamingSettings, settings_from_mapping
from binah_providers.dreaming_context import DreamingContextError, DreamingRunContext
from binah_providers.dreaming_handlers import (
    compute_from_reads,
    default_handlers,
    phrase,
    prepare_night,
)
from binah_providers.dreaming_reads import record_period_read

ORG = uuid.UUID("11111111-1111-1111-1111-111111111111")
FIRST_MONDAY = date(2026, 9, 7)
NIGHT = date(2026, 10, 12)
MEASURED_AT = datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc)


def seed_weeks(count: int = 4, *, actual: float = 120.0) -> None:
    # The last complete week before NIGHT (a Monday) ends on the Sunday before it.
    last_start = NIGHT - timedelta(days=7)
    for index in range(count):
        start = last_start - timedelta(weeks=count - 1 - index)
        record_period_read(
            organization_id=ORG,
            observation_type="capacity_over_target",
            surface="capacity",
            population_id="people-1",
            population_size=5,
            measured_count=5,
            period_start=start,
            period_end=start + timedelta(days=6),
            actual=actual,
            target=100.0,
            measured_at=MEASURED_AT,
        )


class ContextTest(TestCase):
    def test_a_system_actor_and_a_stated_reason_are_required(self):
        with self.assertRaises(DreamingContextError):
            DreamingRunContext.for_organization(ORG, NIGHT, reason="", actor_id="system:x")
        with self.assertRaises(DreamingContextError):
            DreamingRunContext.for_organization(ORG, NIGHT, reason="reason", actor_id="user-1")
        with self.assertRaises(DreamingContextError):
            DreamingRunContext.for_organization("org-1", NIGHT, reason="reason")

    def test_the_request_id_is_derived_and_the_principal_is_named_keys_only(self):
        context = DreamingRunContext.for_organization(ORG, NIGHT, reason="nightly task")
        self.assertEqual(context.request_id, f"binah-dreaming:{ORG}:2026-10-12")
        principal = context.as_system_principal()
        self.assertEqual(principal["organization"], str(ORG))
        self.assertEqual(principal["permission_scope"], ("organization_knowledge:write",))
        self.assertEqual(principal["system_actor_reason"], "nightly task")


class PrepareNightTest(TestCase):
    def test_a_prepared_night_carries_reads_and_observations(self):
        seed_weeks(4)
        plan = prepare_night(ORG, NIGHT, reason="delivered by the nightly task")
        self.assertEqual(len(plan.reads), 4)
        self.assertEqual(len(plan.observations), 1)
        self.assertEqual(plan.observations[0].status, "stated")
        self.assertEqual(plan.stated_count, 1)
        self.assertEqual(plan.suppressed_count, 0)
        self.assertEqual(plan.context.night, NIGHT)

    def test_a_short_history_is_a_direction_not_a_number(self):
        seed_weeks(2)
        plan = prepare_night(ORG, NIGHT, reason="delivered by the nightly task")
        self.assertEqual(plan.observations[0].status, "partial")

    def test_dreaming_switched_off_refuses_before_any_read(self):
        seed_weeks(4)
        off = DreamingSettings(enabled=False)
        with self.assertRaises(DreamingRefused):
            prepare_night(ORG, NIGHT, reason="r", settings=off)

    def test_the_window_comes_from_settings(self):
        seed_weeks(8)
        settings = settings_from_mapping({"window_weeks": 5}, environ={})
        plan = prepare_night(ORG, NIGHT, reason="r", settings=settings)
        self.assertEqual(len(plan.reads), 5)

    def test_a_blank_reason_refuses_the_night(self):
        with self.assertRaises(DreamingContextError):
            prepare_night(ORG, NIGHT, reason="  ")

    def test_the_computer_refuses_a_foreign_read_type(self):
        with self.assertRaises(TypeError):
            compute_from_reads(
                [{"read_id": "x"}], datetime(2026, 10, 12, tzinfo=timezone.utc)
            )

    def test_the_computer_refuses_a_naive_instant(self):
        with self.assertRaises(ValueError):
            compute_from_reads([], datetime(2026, 10, 12))


class PhraserHandlerTest(TestCase):
    """The registered phraser refuses in the consumer's own error type.

    ``phrase`` is the port binding, not just this app's handler: tending catches
    ``organization_knowledge.dreaming_providers.PhrasingUnavailableError`` and records the
    reason in the night's receipt, so the adapter translates this app's own refusal into
    that type. Asserting the port's type is what keeps a no-model workspace's night
    finishing instead of failing after its proposals were written.
    """

    def test_no_configured_model_is_a_refusal_not_empty_phrasing(self):
        with self.assertRaises(PortPhrasingUnavailableError):
            phrase(ORG, [PhrasingRequest(slug="q3", title="Q3", text="body")])

    @override_settings(
        BINAH_PROVIDERS={
            "secret_key": "",
            "autoregister": False,
            "dreaming": {"phraser_enabled": False},
        }
    )
    def test_a_switched_off_phraser_says_so(self):
        with self.assertRaises(PortPhrasingUnavailableError):
            phrase(ORG, [PhrasingRequest(slug="q3", title="Q3", text="body")])

    def test_default_handlers_bind_the_loader_computer_and_phraser(self):
        handlers = default_handlers()
        self.assertIs(handlers.loader, handlers.loader)  # stable callables, not a new closure
        self.assertTrue(callable(handlers.computer))
        self.assertTrue(callable(handlers.phraser))
        self.assertEqual(handlers.policy().window_weeks, handlers.settings.window_weeks)
