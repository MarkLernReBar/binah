"""The judge port: explicit failure when unregistered, a real score when registered."""

from __future__ import annotations

from django.test import SimpleTestCase

from learning_support.judging import (
    JudgeInputs,
    JudgeUnavailable,
    build_judge_inputs,
    personalization_judge_available,
    register_personalization_judge,
    score_personalization,
)


class JudgePortTests(SimpleTestCase):
    def test_unregistered_judge_raises_rather_than_returning_a_default_score(self):
        self.assertFalse(personalization_judge_available())

        with self.assertRaises(JudgeUnavailable):
            score_personalization(judge_inputs={}, subject="A", body="Body")

    def test_a_registered_judge_is_used_and_receives_typed_inputs(self):
        seen = {}

        def judge(inputs, subject, body):
            seen["inputs"] = inputs
            seen["subject"] = subject
            seen["body"] = body
            return {"overall_score": 88, "notes": ["concrete signal"]}

        unregister = register_personalization_judge(judge)
        self.addCleanup(unregister)
        self.assertTrue(personalization_judge_available())

        result = score_personalization(
            judge_inputs={"step_goal": "book a meeting", "relationship_context": "warm"},
            subject="A",
            body="Body",
        )

        self.assertEqual(result["overall_score"], 88)
        self.assertIsInstance(seen["inputs"], JudgeInputs)
        self.assertEqual(seen["inputs"].step_goal, "book a meeting")
        self.assertEqual(seen["inputs"].relationship_context, "warm")
        self.assertEqual(seen["subject"], "A")

    def test_unregistering_restores_the_explicit_failure(self):
        unregister = register_personalization_judge(lambda inputs, subject, body: {"overall_score": 1})
        unregister()

        with self.assertRaises(JudgeUnavailable):
            score_personalization(judge_inputs={}, subject="A", body="Body")

    def test_a_non_callable_is_refused_at_registration(self):
        with self.assertRaises(TypeError):
            register_personalization_judge("not callable")

    def test_build_judge_inputs_degrades_wrong_types_to_empty_values(self):
        inputs = build_judge_inputs(
            {
                "relationship_context": None,
                "recipient_anecdotes": "not a mapping",
                "research": ["also not a mapping"],
                "narrative_pillar": 7,
            }
        )

        self.assertEqual(inputs.relationship_context, "")
        self.assertEqual(inputs.recipient_anecdotes, {})
        self.assertEqual(inputs.research, {})
        self.assertEqual(inputs.narrative_pillar, "7")

    def test_build_judge_inputs_accepts_none(self):
        inputs = build_judge_inputs(None)

        self.assertEqual(inputs, JudgeInputs())
