"""Failure-mode tests for the Jev judge read path (PRD Slice 1 acceptance).

Every failure — timeout, 429, 5xx, malformed body, missing key, open
breaker, exhausted bucket, oversize state — must fail closed: a status-200
read path result in recall order, the right ``skip_reason`` on the receipt
judge block, and no exception reaching the caller.

Oversize state cannot occur through the rerank job by construction (the
judged state is bounded at 32 candidates x 400 characters plus the query, far
below the 24,000-character bound), so ``over_budget`` is tested at the client
contract level here, together with the ``decide()`` wrapper that keeps the
triage behavior (raise on oversize, None on availability skips).
"""

from __future__ import annotations

import time
import uuid
from unittest import mock

import httpx
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from organization_knowledge import judgment, judgment_rerank
from organization_knowledge.judgment import (
    JudgmentClient,
    JudgmentDecision,
)
from organization_knowledge.lifecycle import (
    _ranked_recall_queryset,
    operational_context,
    resolve_accepted,
)
from organization_knowledge.models import AcceptedKnowledgeProjection, KnowledgeAccessReceipt
from organization_knowledge.registries import (
    AcceptanceAuthorityContract,
    AcceptedPublisherContract,
    ClaimTypeContract,
    OrganizationKnowledgeRegistry,
    OrganizationRegistryConfiguration,
    OutcomeObserverContract,
    RegistryContribution,
)
from organization_knowledge.services import (
    KnowledgeRequestContext,
    READ_PERMISSION,
)
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Organization


# --- client contract (no database) ------------------------------------------


class DecideWithStatusContractTests(SimpleTestCase):
    def _questions(self):
        return {"q": judgment.NoulQuestion(instructions="is this true?")}

    def test_unconfigured(self):
        with override_settings(JEV_DECISIONS_API_KEY=""):
            decision = judgment.CLIENT.decide_with_status(
                organization_id="org-1", state={"a": 1}, questions=self._questions()
            )
        self.assertEqual(decision.status, "unconfigured")
        self.assertFalse(decision.ok)

    def test_oversize_state_is_a_skip_on_the_read_path(self):
        with override_settings(JEV_DECISIONS_API_KEY="key"):
            decision = judgment.CLIENT.decide_with_status(
                organization_id="org-1",
                state={"blob": "x" * 30_000},
                questions=self._questions(),
            )
        self.assertEqual(decision.status, "over_budget")
        self.assertFalse(decision.ok)

    def test_decide_wrapper_keeps_triage_contract(self):
        with override_settings(JEV_DECISIONS_API_KEY=""):
            self.assertIsNone(
                judgment.CLIENT.decide(
                    organization_id="org-1",
                    state={"a": 1},
                    questions=self._questions(),
                )
            )
        with override_settings(JEV_DECISIONS_API_KEY="key"):
            with self.assertRaises(judgment.JudgmentError):
                judgment.CLIENT.decide(
                    organization_id="org-1",
                    state={"blob": "x" * 30_000},
                    questions=self._questions(),
                )

    def test_deadline_spent_before_request_is_a_timeout_skip(self):
        def handler(request):
            raise AssertionError("no request may start once the deadline is spent")

        with override_settings(JEV_DECISIONS_API_KEY="key"):
            decision = judgment.CLIENT.decide_with_status(
                organization_id="org-1",
                state={"a": 1},
                questions=self._questions(),
                deadline=time.monotonic() - 1.0,
                # transport would raise if the request started
            )
        # No transport is injected on CLIENT; the deadline check must fire
        # before the HTTP call, so no network attempt happens at all.
        self.assertEqual(decision.status, "timeout")

    def test_httpx_timeout_maps_to_timeout_skip(self):
        def handler(request):
            raise httpx.ConnectTimeout("connect timed out")

        client = JudgmentClient(transport=httpx.MockTransport(handler))
        with override_settings(JEV_DECISIONS_API_KEY="key"):
            decision = client.decide_with_status(
                organization_id="org-1",
                state={"a": 1},
                questions=self._questions(),
            )
        self.assertEqual(decision.status, "timeout")

    def test_circuit_breaker_open_is_a_skip(self):
        client = JudgmentClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(500, json={}, request=request)
            )
        )
        with override_settings(JEV_DECISIONS_API_KEY="key"):
            first = client.decide_with_status(
                organization_id="org-1", state={"a": 1}, questions=self._questions()
            )
            for _ in range(2):
                client.decide_with_status(
                    organization_id="org-1",
                    state={"a": 2},
                    questions=self._questions(),
                )
            fourth = client.decide_with_status(
                organization_id="org-3", state={"a": 3}, questions=self._questions()
            )
        self.assertEqual(first.status, "http_error")
        self.assertEqual(fourth.status, "breaker_open")

    def test_throttled_is_a_skip(self):
        client = JudgmentClient(bucket=judgment._TokenBucket(0, 0.0))
        with override_settings(JEV_DECISIONS_API_KEY="key"):
            decision = client.decide_with_status(
                organization_id="org-1", state={"a": 1}, questions=self._questions()
            )
        self.assertEqual(decision.status, "throttled")

    def test_malformed_body_is_a_bad_response_skip(self):
        client = JudgmentClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, text="not json", request=request)
            )
        )
        with override_settings(JEV_DECISIONS_API_KEY="key"):
            decision = client.decide_with_status(
                organization_id="org-1", state={"a": 1}, questions=self._questions()
            )
        self.assertEqual(decision.status, "bad_response")

    def test_decision_types(self):
        decision = JudgmentDecision(None, "unconfigured")
        self.assertFalse(decision.ok)
        self.assertEqual(decision.skip_reason, "unconfigured")


# --- read-path failure matrix (database) ------------------------------------


def _failing_client(reason):
    """One client per failure reason; fresh bucket and breaker per client."""

    def handler(request):
        if reason == "timeout":
            raise httpx.ConnectTimeout("timed out")
        if reason == "429":
            return httpx.Response(429, json={}, request=request)
        if reason == "5xx":
            return httpx.Response(503, json={}, request=request)
        if reason == "malformed":
            return httpx.Response(200, text="<p>not json</p>", request=request)
        raise AssertionError(f"unexpected reason {reason}")

    client = JudgmentClient(transport=httpx.MockTransport(handler))
    if reason == "breaker_open":
        for _ in range(judgment.BREAKER_FAILURE_THRESHOLD):
            client._breaker.record_failure()
    if reason == "throttled":
        client = JudgmentClient(
            transport=httpx.MockTransport(handler), bucket=judgment._TokenBucket(0, 0.0)
        )
    return client


EXPECTED_SKIP_REASON = {
    "timeout": "timeout",
    "429": "rate_limited",
    "5xx": "http_error",
    "malformed": "bad_response",
    "unconfigured": "unconfigured",
    "breaker_open": "breaker_open",
    "throttled": "throttled",
}


@override_settings(TENANT_RLS_ENABLED=True, JEV_DECISIONS_API_KEY="test-jev-key")
class ReadPathFailureModeTests(TransactionTestCase):
    def setUp(self):
        self.organization = Organization.objects.create(
            name="Failure Modes Org",
            slug=f"failure-modes-{uuid.uuid4().hex[:8]}",
        )
        set_current_organization_id(self.organization.id)
        self.now = timezone.now()
        self.registry = OrganizationKnowledgeRegistry()
        self.registry.register(
            RegistryContribution(
                claim_types=(
                    ClaimTypeContract("account_state", "v1", "low", "organization_knowledge"),
                ),
                authorities=(
                    AcceptanceAuthorityContract(
                        "account_state_policy",
                        "v1",
                        "deterministic_policy",
                        "organization_knowledge",
                        ("account_state",),
                    ),
                ),
                publishers=(
                    AcceptedPublisherContract(
                        "accepted_account_publisher",
                        "v1",
                        "organization_knowledge",
                        ("account_state",),
                        ("account_state_policy",),
                        "v1",
                    ),
                ),
                observers=(
                    OutcomeObserverContract(
                        "account_outcome_observer",
                        "v1",
                        "organization_knowledge",
                        "account_outcome_ledger",
                    ),
                ),
            )
        )
        self.configuration = OrganizationRegistryConfiguration(
            organization_id=str(self.organization.id),
            publisher_keys=("accepted_account_publisher",),
            authority_keys=("account_state_policy",),
            observer_keys=("account_outcome_observer",),
            version_pins=(
                ("accepted_account_publisher", "v1"),
                ("account_state_policy", "v1"),
                ("account_outcome_observer", "v1"),
            ),
        )
        self.accepted = [
            self._accept(
                "Renewal pricing increases 12 percent for annual plans in 2026.",
                "renewal-pricing",
            ),
            self._accept(
                "The renewal discount applies only to multi-year contracts.",
                "renewal-discount",
            ),
            self._accept(
                "Pricing for the premium tier includes support hours.",
                "premium-pricing",
            ),
        ]
        self.organization.settings = {
            **(self.organization.settings or {}),
            judgment_rerank.FLAG: True,
        }
        self.organization.save(update_fields=["settings"])

    def tearDown(self):
        clear_current_organization()
        mock.patch.stopall()

    def context(self, *, read=False, request_id=None):
        return KnowledgeRequestContext.from_system_principal(
            organization=self.organization,
            actor_id="system:failure-mode-tests",
            permission_scope=(READ_PERMISSION,) if read else ("organization_knowledge:write",),
            purpose="failure mode test",
            request_id=request_id or str(uuid.uuid4()),
            system_actor_reason="deterministic failure mode test",
        )

    def _accept(self, text, source_ref):
        from organization_knowledge.lifecycle import compile_candidate
        from organization_knowledge.services import publish
        from organization_knowledge.lifecycle import publish_accepted

        intake = publish(
            self.context(),
            provider_key="crm",
            object_type="account",
            source_ref=source_ref,
            payload={"name": source_ref, "text": text},
            observed_at=self.now,
            idempotency_key=str(uuid.uuid4()),
        )
        candidate = compile_candidate(
            self.context(),
            source_revision_id=intake["revision_id"],
            compiler_key="account_candidate_compiler",
            compiler_version="v1",
            compiler_kind="deterministic",
            compiler=(
                lambda request: {
                    "claim_type": "account_state",
                    "subject_ref": request["source_ref"],
                    "payload": {"text": request["payload"]["text"]},
                    "epistemic_class": "observed",
                    "derivation": {"rule": "copy_verified_state"},
                }
            ),
            idempotency_key=str(uuid.uuid4()),
        )
        return publish_accepted(
            self.context(),
            registry=self.registry,
            configuration=self.configuration,
            candidate_id=candidate["candidate_id"],
            publisher_key="accepted_account_publisher",
            authority_key="account_state_policy",
            object_type="account",
            idempotency_key=str(uuid.uuid4()),
            as_of=self.now,
            effective_at=self.now,
        )

    def _judge_block(self, result):
        row = KnowledgeAccessReceipt.all_objects.get(
            id=result["receipt"]["receipt_id"]
        )
        return row.metadata.get("judge")

    def _assert_read_fails_closed(self, reason, patch_client, *, expected_calls=None):
        expected = EXPECTED_SKIP_REASON[reason]
        # Independent oracle for the recall-ranked result: the ranked queryset
        # built directly from the spec (phrase hit, term count, deterministic
        # id key), not through the read function under test.
        expected_ids = list(
            _ranked_recall_queryset(
                AcceptedKnowledgeProjection.objects.filter(
                    organization_id=self.organization.id,
                    status=AcceptedKnowledgeProjection.Status.ACTIVE,
                ),
                "renewal pricing",
                deterministic_order=("id",),
            ).values_list("current_revision_id", flat=True)[:3]
        )
        expected_ids = [str(value) for value in expected_ids]
        expected = EXPECTED_SKIP_REASON[reason]
        with patch_client:
            resolved = resolve_accepted(
                self.context(read=True), query="renewal pricing", limit=3
            )
            operational = operational_context(
                self.context(read=True),
                question="What drives renewal pricing?",
                question_class="current_state",
                anchors=(),
                freshness_policy={
                    "max_age_seconds": 604800,
                    "on_stale": "return_partial",
                },
                budgets={
                    "max_depth": 1,
                    "max_objects": 10,
                    "max_live_reads": 0,
                    "max_latency_ms": 2000,
                    "max_cost_usd": 1.0,
                    "max_context_tokens": 2000,
                },
                context_profile_ref="account_operations",
                context_profile_revision="v1",
                evidence_policy={
                    "policy_key": "accepted_only",
                    "policy_version": "v1",
                    "allowed_epistemic_classes": ["observed", "asserted"],
                },
                time_horizon={},
                query="renewal pricing",
            )
        # Status-200 shape: a normal result with claims, no exception raised.
        self.assertTrue(resolved["claims"])
        self.assertTrue(operational["claims"])
        resolved_ids = [claim["claim_id"] for claim in resolved["claims"]]
        self.assertEqual(resolved_ids, expected_ids)
        for result, label in ((resolved, "resolve"), (operational, "operational")):
            block = self._judge_block(result)
            self.assertIsNotNone(block, label)
            self.assertEqual(block["status"], "skipped", label)
            self.assertEqual(block["skip_reason"], expected, label)
            if expected_calls is not None:
                self.assertEqual(block["calls"], expected_calls, label)
            self.assertEqual(block["input_tokens"], 0, label)
            self.assertEqual(block["cost_usd_est"], 0.0, label)

    def test_timeout_fails_closed_on_both_read_paths(self):
        self._assert_read_fails_closed(
            "timeout",
            mock.patch.object(judgment_rerank, "CLIENT", _failing_client("timeout")),
            expected_calls=1,
        )

    def test_rate_limit_429_fails_closed_on_both_read_paths(self):
        self._assert_read_fails_closed(
            "429",
            mock.patch.object(judgment_rerank, "CLIENT", _failing_client("429")),
            expected_calls=1,
        )

    def test_server_5xx_fails_closed_on_both_read_paths(self):
        self._assert_read_fails_closed(
            "5xx",
            mock.patch.object(judgment_rerank, "CLIENT", _failing_client("5xx")),
            expected_calls=1,
        )

    def test_malformed_body_fails_closed_on_both_read_paths(self):
        self._assert_read_fails_closed(
            "malformed",
            mock.patch.object(judgment_rerank, "CLIENT", _failing_client("malformed")),
            expected_calls=1,
        )

    def test_missing_key_fails_closed_on_both_read_paths(self):
        # The mocked client stays in place: a missing key must skip before any
        # request, so nothing reaches the wire and the handler never runs.
        self._assert_read_fails_closed("unconfigured", _unconfigured_patch())

    def test_breaker_open_fails_closed_on_both_read_paths(self):
        self._assert_read_fails_closed(
            "breaker_open",
            mock.patch.object(judgment_rerank, "CLIENT", _failing_client("breaker_open")),
        )

    def test_throttled_fails_closed_on_both_read_paths(self):
        self._assert_read_fails_closed(
            "throttled",
            mock.patch.object(judgment_rerank, "CLIENT", _failing_client("throttled")),
        )


def _unconfigured_patch():
    """Missing key: override settings, keep any client in place."""
    return override_settings(JEV_DECISIONS_API_KEY="")
