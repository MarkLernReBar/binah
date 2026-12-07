"""Ingestion: a decided comparison becomes exactly one ContentEdit.

Ported from the source's ``backend/tests/test_trainer_ingestion.py``, with the
sequence anchor supplied by the resolver port this build uses
(``learning_support.sequences``) instead of a ``sequences`` table.
"""

from __future__ import annotations

import uuid

from django.test import TestCase

from learning_support.models import AIPreference, ContentEdit
from learning_support.sequences import (
    register_calibration_sequence_resolver,
    resolve_calibration_sequence_id,
)
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import tenant_database_unit_if_unbound
from trainer.ingestion import ingest_trainer_comparison_edit
from trainer.models import TrainerComparison, TrainerSession
from trainer.services import (
    approve_session_for_client_review,
    bulk_create_comparisons,
    create_trainer_session,
)
from trainer.tests.factories import make_member, make_organization, make_profile


class IngestionTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.enterContext(tenant_database_unit_if_unbound(self.organization.pk, using=current_tenant_db_alias()))
        self.user = make_member(organization=self.organization)
        self.profile = make_profile(organization=self.organization, name="Trainer Ingestion")
        self.sequence_id = str(uuid.uuid4())

    def _decided(self, *, choice=TrainerComparison.Choice.A, edit_text=""):
        session = create_trainer_session(
            organization=self.organization,
            context_profile=self.profile,
            created_by=self.user,
        )
        comparison = bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "candidate_a": {"body": "Original A body"},
                    "candidate_b": {"body": "Original B body"},
                }
            ],
        )[0]
        comparison.choice = choice
        comparison.edit_text = edit_text
        comparison.prescreen_status = TrainerComparison.PrescreenStatus.PASSED
        comparison.save()
        return comparison

    def test_without_a_connector_the_edit_teaches_the_assigned_member(self):
        comparison = self._decided(edit_text="Short")
        first = ingest_trainer_comparison_edit(comparison=comparison)
        again = ingest_trainer_comparison_edit(comparison=comparison)
        self.assertTrue(first["ingested"])
        self.assertEqual(first["learning_stats"]["edits_processed"], 1)
        self.assertEqual(again["reason"], "already_ingested")
        edit = ContentEdit.objects.get(pk=first["content_edit_id"])
        self.assertIsNone(edit.sequence_id)
        self.assertEqual(edit.edited_by_id, self.user.pk)
        pref = AIPreference.objects.get(organization=self.organization, user=self.user,
                                        sequence_id=None, preference_key="preferred_word_count")
        self.assertEqual(pref.sample_count, 1)

    def test_a_connector_can_leave_the_sequence_unspecified(self):
        self.addCleanup(register_calibration_sequence_resolver(lambda organization: None))
        result = ingest_trainer_comparison_edit(comparison=self._decided())
        self.assertTrue(result["ingested"])
        self.assertIsNone(ContentEdit.objects.get(pk=result["content_edit_id"]).sequence_id)

    def test_ingest_creates_one_content_edit_and_learns_from_it(self):
        self.addCleanup(
            register_calibration_sequence_resolver(lambda organization: self.sequence_id)
        )
        comparison = self._decided(edit_text="Edited calibration body")

        result = ingest_trainer_comparison_edit(comparison=comparison)

        self.assertTrue(result["ingested"])
        edit = ContentEdit.objects.get(id=result["content_edit_id"])
        self.assertEqual(edit.original_body, "Original A body")
        self.assertEqual(edit.edited_body, "Edited calibration body")
        self.assertEqual(edit.sequence_id, uuid.UUID(self.sequence_id))
        self.assertEqual(edit.ai_inferred_preference["source"], "trainer_pairwise")
        self.assertEqual(
            edit.ai_inferred_preference["trainer_comparison_id"], str(comparison.id)
        )
        self.assertTrue(edit.is_processed)
        self.assertIsNotNone(edit.processed_at)
        # The learner ran. Both bodies are three words with no tone signal, so it
        # infers nothing from THIS edit -- which is the honest result, and the
        # reason the assertion is on the reported stats rather than on a
        # preference that does not exist.
        self.assertEqual(
            result["learning_stats"],
            {
                "edits_processed": 1,
                "preferences_created": 0,
                "preferences_updated": 0,
                "events_logged": 0,
            },
        )
        self.assertEqual(AIPreference.objects.count(), 0)

    def test_the_same_comparison_is_never_ingested_twice(self):
        self.addCleanup(
            register_calibration_sequence_resolver(lambda organization: self.sequence_id)
        )
        comparison = self._decided()

        first = ingest_trainer_comparison_edit(comparison=comparison)
        second = ingest_trainer_comparison_edit(comparison=comparison)

        self.assertTrue(first["ingested"])
        self.assertEqual(second["reason"], "already_ingested")
        self.assertEqual(second["content_edit_id"], first["content_edit_id"])
        self.assertEqual(ContentEdit.objects.count(), 1)

    def test_neither_ingests_nothing(self):
        self.addCleanup(
            register_calibration_sequence_resolver(lambda organization: self.sequence_id)
        )
        comparison = self._decided(choice=TrainerComparison.Choice.NEITHER)

        self.assertEqual(
            ingest_trainer_comparison_edit(comparison=comparison),
            {"ingested": False, "reason": "no_winning_choice"},
        )

    def test_empty_candidate_bodies_and_no_edit_ingests_nothing(self):
        self.addCleanup(
            register_calibration_sequence_resolver(lambda organization: self.sequence_id)
        )
        session = create_trainer_session(
            organization=self.organization, context_profile=self.profile
        )
        comparison = bulk_create_comparisons(
            session=session,
            rows=[
                {
                    "assigned_to": self.user,
                    "candidate_a": {"body": ""},
                    "candidate_b": {"body": "B"},
                }
            ],
        )[0]
        comparison.choice = TrainerComparison.Choice.A
        comparison.save(update_fields=["choice", "updated_at"])

        self.assertEqual(
            ingest_trainer_comparison_edit(comparison=comparison),
            {"ingested": False, "reason": "empty_candidate_bodies"},
        )


class ResolverPortTests(TestCase):
    def test_unregistered_resolver_resolves_to_none(self):
        self.assertIsNone(resolve_calibration_sequence_id(organization=object()))

    def test_registration_returns_an_unregister_that_restores_the_absence(self):
        unregister = register_calibration_sequence_resolver(lambda organization: "abc")
        self.assertEqual(resolve_calibration_sequence_id(organization=object()), "abc")
        unregister()
        self.assertIsNone(resolve_calibration_sequence_id(organization=object()))

    def test_a_resolver_may_answer_an_object_with_an_id(self):
        class _Sequence:
            id = "11111111-1111-1111-1111-111111111111"

        self.addCleanup(register_calibration_sequence_resolver(lambda organization: _Sequence()))
        self.assertEqual(
            resolve_calibration_sequence_id(organization=object()),
            "11111111-1111-1111-1111-111111111111",
        )
