"""The pre-screen judge: the workspace's own model, the source rubric, no invented score.

Every case here runs the real resolver against a real ``ProviderSettings`` row and
a REAL injected transport, so the only thing that is not production is the HTTP
call itself. That is deliberate: the property under test is "this workspace's
configuration decides whether and how a candidate is scored", and a stubbed
resolver would prove a wiring that does not exist.
"""

from __future__ import annotations

import json

from django.test import TestCase

from binah_providers.model_resolution import save_provider_settings
from learning_support.judging import JudgeUnavailable, score_personalization
from learning_support.personalization_judge import (
    apply_score_calibration,
    derive_overall_score,
    score_with_workspace_provider,
    set_judge_transport,
    workspace_judge_status,
)
from trainer.tests.factories import make_organization


def judge_payload(score: int = 4, **overrides) -> dict:
    """A judge answer shaped exactly like the source's schema."""

    payload = {
        "overall_score": 0,
        "scores": {
            key: score
            for key in (
                "novelty",
                "human_sound",
                "anecdote_weaving",
                "pillar_alignment",
                "credibility",
                "cta_quality",
            )
        },
        "evidence": {"used_signal": "new warehouse", "bridge": "present", "generic_phrases": []},
        "diagnostics": {
            "is_generic": False,
            "is_repetitive": False,
            "signal_aside": False,
            "non_sequitur_bridge": False,
            "overclaims": [],
            "failure_modes": [],
            "primary_failure": "none",
        },
        "best_fix": "nothing",
    }
    payload.update(overrides)
    return payload


class RecordingTransport:
    """The injected model transport. Returns one canned answer, records every call."""

    def __init__(self, content: dict | str | None = None, *, status: int = 200) -> None:
        self.status = status
        self.content = json.dumps(judge_payload(4)) if content is None else content
        self.calls: list[dict] = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": dict(payload),
                "timeout": timeout,
            }
        )
        if self.status != 200:
            return self.status, json.dumps({"error": "upstream refused"})
        body = {
            "choices": [
                {"message": {"content": self.content if isinstance(self.content, str) else json.dumps(self.content)}}
            ]
        }
        return self.status, json.dumps(body)


class WorkspaceConfigurationTests(TestCase):
    """An unconfigured workspace refuses; it never scores."""

    def setUp(self):
        self.organization = make_organization(name="Unconfigured")

    def test_no_provider_row_is_a_named_refusal_not_a_score(self):
        status_payload = workspace_judge_status(self.organization)

        self.assertFalse(status_payload["available"])
        self.assertEqual(status_payload["reason_code"], "provider_settings_missing")
        self.assertIn("trainer", status_payload["reason"].lower())

        with self.assertRaises(JudgeUnavailable):
            score_with_workspace_provider(
                organization=self.organization,
                judge_inputs={},
                subject="A",
                body="Body A",
            )

    def test_a_disabled_provider_is_a_refusal_and_says_so(self):
        save_provider_settings(
            self.organization,
            provider="openai",
            model="gpt-4o-mini",
            api_key="sk-workspace-key",
            api_base_url="https://models.example/v1",
            is_enabled=False,
        )

        self.assertFalse(workspace_judge_status(self.organization)["available"])
        with self.assertRaises(JudgeUnavailable):
            score_with_workspace_provider(
                organization=self.organization,
                judge_inputs={},
                subject="A",
                body="Body A",
            )

    def test_a_deployment_without_the_provider_layer_refuses_clearly(self):
        """The pre-screen must refuse, not raise an ImportError mid-loop."""

        import sys
        from unittest.mock import patch

        with patch.dict(sys.modules, {"binah_providers.model_resolution": None}):
            self.assertFalse(workspace_judge_status(self.organization)["available"])
            with self.assertRaises(JudgeUnavailable):
                score_with_workspace_provider(
                    organization=self.organization,
                    judge_inputs={},
                    subject="A",
                    body="Body A",
                )

    def test_an_enabled_provider_reports_the_model_it_would_use(self):
        save_provider_settings(
            self.organization,
            provider="openai",
            model="gpt-4o-mini",
            api_key="sk-workspace-key",
            api_base_url="https://models.example/v1",
        )

        status_payload = workspace_judge_status(self.organization)

        self.assertTrue(status_payload["available"])
        self.assertEqual(status_payload["provider"], "openai")
        self.assertEqual(status_payload["model"], "gpt-4o-mini")
        # The status read never decrypts or echoes the key.
        self.assertNotIn("sk-workspace-key", json.dumps(status_payload))


class ScoringTests(TestCase):
    def setUp(self):
        self.organization = make_organization(name="Configured")
        save_provider_settings(
            self.organization,
            provider="openai",
            model="gpt-4o-mini",
            api_key="sk-workspace-key",
            api_base_url="https://models.example/v1",
            simple_model="gpt-4o-mini",
        )

    def _score(self, transport, *, subject="Your Q3 rollout", body="Body text"):
        unregister = set_judge_transport(transport)
        self.addCleanup(unregister)
        return score_personalization(
            judge_inputs={"step_goal": "book a meeting", "recipient_anecdotes": {}},
            subject=subject,
            body=body,
            organization=self.organization,
        )

    def test_the_request_uses_the_workspaces_model_key_and_endpoint(self):
        transport = RecordingTransport()

        self._score(transport, subject="Warehouse go-live", body="Saw the warehouse go live.")

        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(call["url"], "https://models.example/v1/chat/completions")
        self.assertEqual(call["headers"]["Authorization"], "Bearer sk-workspace-key")
        self.assertEqual(call["payload"]["model"], "gpt-4o-mini")
        messages = call["payload"]["messages"]
        self.assertIn("personalized outbound sales emails", messages[0]["content"])
        self.assertIn("Return ONLY a JSON object", messages[0]["content"])
        self.assertIn("anecdote_weaving", messages[0]["content"])
        self.assertIn("Warehouse go-live", messages[1]["content"])
        self.assertIn("Saw the warehouse go live.", messages[1]["content"])

    def test_the_source_formula_derives_the_score_from_the_sub_scores(self):
        result = self._score(RecordingTransport(judge_payload(3)))

        # Three on every dimension is 60 by the source's formula, and no
        # calibration floor or cap applies to it.
        self.assertEqual(result["overall_score"], 60)
        self.assertEqual(result["judge_provider"], "openai")
        self.assertEqual(result["judge_model"], "gpt-4o-mini")

    def test_the_models_own_overall_number_does_not_override_the_formula(self):
        transport = RecordingTransport(judge_payload(2, overall_score=99))

        result = self._score(transport)

        # Two on every dimension is 40; the model's own 99 is ignored, exactly as
        # the source's ``_derived_overall_score`` does.
        self.assertEqual(result["overall_score"], 40)

    def test_the_source_calibration_floors_and_caps(self):
        strong = judge_payload(5, overall_score=100)
        self.assertEqual(apply_score_calibration(strong)["overall_score"], 100)
        # Four on every dimension derives 80, and the source's "strong weaving"
        # floor lifts it to 85.
        fours = judge_payload(4, overall_score=80)
        self.assertEqual(apply_score_calibration(fours)["overall_score"], 85)
        strong_weaving = judge_payload(4, overall_score=60, scores={
            "novelty": 4, "human_sound": 4, "anecdote_weaving": 4,
            "pillar_alignment": 2, "credibility": 2, "cta_quality": 2,
        })
        self.assertEqual(apply_score_calibration(strong_weaving)["overall_score"], 85)
        overclaiming = judge_payload(5, overall_score=100, diagnostics={
            "is_generic": False, "is_repetitive": False, "signal_aside": False,
            "non_sequitur_bridge": False, "overclaims": ["100% lift"],
            "failure_modes": ["speculative_or_overclaim"], "primary_failure": "speculative_or_overclaim",
        })
        # Strong copy with an overclaim is capped at 65: credibility outranks polish.
        self.assertEqual(apply_score_calibration(overclaiming)["overall_score"], 65)

    def test_an_unusable_sub_score_falls_back_to_a_bounded_model_score(self):
        transport = RecordingTransport(judge_payload(4, scores={"novelty": 9}, overall_score=72))

        result = self._score(transport)

        self.assertIsNone(derive_overall_score({"scores": {"novelty": 9}}))
        self.assertEqual(result["overall_score"], 72)

    def test_a_transport_fault_is_a_refusal_not_a_zero(self):
        class Boom:
            def __call__(self, *args, **kwargs):
                raise ConnectionError("no route to host")

        with self.assertRaises(JudgeUnavailable):
            self._score(Boom())

    def test_a_non_2xx_answer_is_a_refusal(self):
        with self.assertRaises(JudgeUnavailable) as refusal:
            self._score(RecordingTransport(status=429))
        self.assertIn("429", str(refusal.exception))

    def test_unparseable_output_is_a_refusal(self):
        with self.assertRaises(JudgeUnavailable):
            self._score(RecordingTransport("not json at all"))

    def test_output_without_any_usable_score_is_a_refusal(self):
        unusable = judge_payload(4, scores={}, overall_score="high")

        with self.assertRaises(JudgeUnavailable):
            self._score(RecordingTransport(unusable))

    def test_the_transport_slot_is_single_and_unwinds_to_the_previous(self):
        first = RecordingTransport()
        second = RecordingTransport(judge_payload(2))
        unregister_first = set_judge_transport(first)
        self.addCleanup(unregister_first)
        unregister_second = set_judge_transport(second)
        self.addCleanup(unregister_second)

        # One slot: the second registration is the one in use, not an addition.
        self.assertEqual(self._score_through_current_transport()["overall_score"], 40)

        # Unregistering it restores the transport it replaced, so a test (or a
        # nested caller) cannot silently disable the process's judge.
        unregister_second()
        self.assertEqual(self._score_through_current_transport()["overall_score"], 85)

    def _score_through_current_transport(self):
        return score_personalization(
            judge_inputs={}, subject="A", body="Body", organization=self.organization
        )
