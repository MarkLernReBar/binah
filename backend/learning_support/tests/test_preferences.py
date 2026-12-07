"""The learning loop: edits in, preferences and events out.

No upstream test covers ``PreferenceLearningService`` directly (the source's
coverage reaches it only through the trainer's ingestion arm), so these cases are
written here against the ported behavior: the inference rules, the confidence
maths, the scope key, and the batch boundary.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from django.test import TestCase

from learning_support.models import AIPreference, ContentEdit, PreferenceLearningEvent
from learning_support.preferences import PreferenceLearningService
from learning_support.tests.test_factories import (
    make_organization,
    make_user,
)


def _edit(organization, *, edited_by=None, original="", edited="", subject_pair=("", ""), **kwargs):
    return ContentEdit.objects.create(
        organization=organization,
        edited_by=edited_by,
        original_subject=subject_pair[0],
        original_body=original,
        edited_subject=subject_pair[1],
        edited_body=edited,
        edit_type=kwargs.pop("edit_type", "body_change"),
        **kwargs,
    )


class LengthInferenceTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.user = make_user()
        self.service = PreferenceLearningService(self.organization)

    def test_shortening_by_more_than_twenty_percent_learns_concise(self):
        edit = _edit(
            self.organization,
            edited_by=self.user,
            original="one two three four five six seven eight nine ten",
            edited="one two",
            word_count_delta=-8,
        )

        stats = self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        self.assertEqual(stats["edits_processed"], 1)
        preference = AIPreference.all_objects.get(
            organization=self.organization, preference_key="preferred_word_count"
        )
        self.assertEqual(preference.preference_value["preference"], "concise")
        self.assertEqual(preference.category, "length")

    def test_lengthening_by_more_than_twenty_percent_learns_detailed(self):
        edit = _edit(
            self.organization,
            edited_by=self.user,
            original="one two",
            edited="one two three four five six",
            word_count_delta=4,
        )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        preference = AIPreference.all_objects.get(organization=self.organization, preference_key="preferred_word_count")
        self.assertEqual(preference.preference_value["preference"], "detailed")

    def test_a_small_length_change_learns_nothing_about_length(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="one two three four five",
            edited="one two three four five six",
            word_count_delta=1,
        )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        self.assertFalse(
            AIPreference.all_objects.filter(organization=self.organization, preference_key="preferred_word_count").exists()
        )


class ToneInferenceTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.user = make_user()
        self.service = PreferenceLearningService(self.organization)

    def test_removing_exclamation_marks_learns_a_formal_tone(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="Great news!!!",
            edited="Great news.",
            word_count_delta=0,
        )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        preference = AIPreference.all_objects.get(organization=self.organization, preference_key="preferred_tone")
        self.assertEqual(preference.preference_value["formality"], "formal")
        self.assertTrue(preference.preference_value["avoid_exclamations"])

    def test_adding_exclamation_marks_learns_a_casual_tone(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="Great news.",
            edited="Great news!!",
            word_count_delta=0,
        )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        preference = AIPreference.all_objects.get(organization=self.organization, preference_key="preferred_tone")
        self.assertEqual(preference.preference_value["formality"], "casual")
        self.assertTrue(preference.preference_value["use_exclamations"])

    def test_an_unchanged_tone_learns_no_tone_preference(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="Great news.",
            edited="Great news indeed.",
            word_count_delta=1,
        )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        self.assertFalse(AIPreference.all_objects.filter(organization=self.organization, preference_key="preferred_tone").exists())


class SubjectAndCtaInferenceTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.user = make_user()
        self.service = PreferenceLearningService(self.organization)

    def test_a_changed_subject_learns_its_length_band(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="Original subject line",
            edited="Short one",
            word_count_delta=0,
            subject_pair=("Original subject line", "Short one"),
        )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        preference = AIPreference.all_objects.get(organization=self.organization, preference_key="preferred_subject_length")
        self.assertEqual(preference.preference_value["preference"], "short")
        self.assertEqual(preference.preference_value["target_length"], len("Short one"))

    def test_a_cta_style_change_is_detected(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="Let me know.",
            edited="Would you be open to a quick call?",
            word_count_delta=3,
        )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        preference = AIPreference.all_objects.get(organization=self.organization, preference_key="preferred_cta_style")
        self.assertEqual(preference.preference_value["preferred_style"], "question")


class ScopeAndConfidenceTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.user = make_user()
        self.service = PreferenceLearningService(self.organization)

    def test_preferences_are_user_scoped_when_the_edit_names_an_editor(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="one two three four five",
            edited="one",
            word_count_delta=-4,
        )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        preference = AIPreference.all_objects.get(organization=self.organization, preference_key="preferred_word_count")
        self.assertEqual(preference.user_id, self.user.id)
        self.assertIsNone(preference.sequence_id)

    def test_a_repeat_raises_the_sample_count_and_the_confidence(self):
        for _ in range(2):
            _edit(
                self.organization,
                edited_by=self.user,
                original="one two three four five",
                edited="one",
                word_count_delta=-4,
            )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)
        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        preference = AIPreference.all_objects.get(organization=self.organization, preference_key="preferred_word_count")
        self.assertEqual(preference.sample_count, 2)
        self.assertEqual(
            preference.confidence_score, Decimal("0.1") + Decimal("2") * Decimal("0.05")
        )
        self.assertEqual(preference.confidence_level, "low")

    def test_a_sequence_scoped_edit_keeps_its_sequence(self):
        sequence_id = uuid.uuid4()
        _edit(
            self.organization,
            edited_by=self.user,
            original="one two three four five",
            edited="one",
            word_count_delta=-4,
            sequence_id=sequence_id,
        )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        preference = AIPreference.all_objects.get(organization=self.organization, preference_key="preferred_word_count")
        self.assertEqual(preference.sequence_id, sequence_id)


class EventAndProcessingTests(TestCase):
    def setUp(self):
        self.organization = make_organization()
        self.user = make_user()
        self.service = PreferenceLearningService(self.organization)

    def test_every_inference_logs_one_event_and_marks_the_edit_processed(self):
        edit = _edit(
            self.organization,
            edited_by=self.user,
            original="one two three four five",
            edited="one",
            word_count_delta=-4,
        )

        stats = self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        self.assertEqual(stats["events_logged"], stats["preferences_created"])
        self.assertTrue(
            PreferenceLearningEvent.all_objects.filter(organization=self.organization, triggered_by_edit=edit).exists()
        )
        event = PreferenceLearningEvent.all_objects.filter(organization=self.organization, triggered_by_edit=edit).first()
        self.assertEqual(event.event_type, "created")
        self.assertEqual(event.triggered_by_user_id, self.user.id)
        edit.refresh_from_db()
        self.assertTrue(edit.is_processed)
        self.assertIsNotNone(edit.processed_at)

    def test_a_processed_edit_is_never_processed_again(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="one two three four five",
            edited="one",
            word_count_delta=-4,
        )
        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        second = self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        self.assertEqual(second["edits_processed"], 0)

    def test_the_magnitude_floor_excludes_a_trivial_edit(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="one two three four five",
            edited="one two three four five six",
            word_count_delta=1,
            edit_magnitude=Decimal("0.05"),
        )

        stats = self.service.process_content_edits(user=self.user)

        self.assertEqual(stats["edits_processed"], 0)

    def test_explicit_preferences_stamped_on_the_edit_are_learned(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="body",
            edited="body",
            word_count_delta=0,
            ai_inferred_preference={
                "explicit_preferences": [
                    {
                        "category": "closing",
                        "key": "preferred_closing",
                        "value": {"style": "direct"},
                        "reasoning": "operator said so",
                    }
                ]
            },
        )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        preference = AIPreference.all_objects.get(organization=self.organization, preference_key="preferred_closing")
        self.assertEqual(preference.preference_value, {"style": "direct"})
        self.assertEqual(preference.description, "operator said so")

    def test_an_off_vocabulary_explicit_preference_is_dropped(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="body",
            edited="body",
            word_count_delta=0,
            ai_inferred_preference={
                "explicit_preferences": [
                    {"category": "not_a_category", "key": "k", "value": {}},
                    {"category": "closing", "key": "", "value": {}},
                    "not-a-dict",
                ]
            },
        )

        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        self.assertEqual(AIPreference.all_objects.filter(organization=self.organization).count(), 0)

    def test_reset_preferences_deactivates_only_the_named_scope(self):
        _edit(
            self.organization,
            edited_by=self.user,
            original="one two three four five",
            edited="one",
            word_count_delta=-4,
        )
        self.service.process_content_edits(user=self.user, min_edit_magnitude=0)

        count = self.service.reset_preferences(user=self.user)

        self.assertEqual(count, AIPreference.all_objects.filter(organization=self.organization).count())
        self.assertFalse(AIPreference.all_objects.filter(organization=self.organization, is_active=True).exists())
