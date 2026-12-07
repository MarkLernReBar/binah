"""Two independent database connections retry the same evidence submission."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import connection, connections
from django.utils import timezone

from knowledge_inputs.models import KnowledgeInputEvent
from knowledge_inputs.service import InputRequestContext, declare_input_binding, submit_input
from knowledge_inputs.tests.support import INTERACTION_DECLARATION, organization_test_scope
from users.models import Organization


@pytest.mark.django_db(transaction=True)
def test_simultaneous_submissions_share_one_ledger_entry():
    if connection.vendor != "postgresql":
        pytest.skip("Concurrency contract requires PostgreSQL")
    org = Organization.objects.create(name="Input test", slug="input-retry")
    def context(action):
        return InputRequestContext.from_system_principal(
            organization=org, actor_id="system:test", action=action,
            purpose="Input retry test", request_id="same-input",
        )

    with organization_test_scope(org):
        declare_input_binding(context("declare"), INTERACTION_DECLARATION)
    start = Barrier(2)
    observed = timezone.now()

    def submit():
        try:
            start.wait(timeout=10)
            with organization_test_scope(org):
                return submit_input(
                    context("submit"), binding_key="call_transcript_intake",
                    provider_key="interaction_record_evidence", object_type="conversation_transcript",
                    claim_type="decision_rationale", source_ref="transcript:example",
                    payload={"text": "The customer confirmed the delivery date."},
                    observed_at=observed, idempotency_key="confirmed",
                )
        finally:
            connections.close_all()

    with patch("knowledge_inputs.ports.deliver_intake", return_value={"revision_id": "example"}) as deliver:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(submit) for _ in range(2)]
            first, second = [result.result(timeout=20) for result in results]
        deliver.assert_called_once()
    assert first["submission_id"] == second["submission_id"]
    with organization_test_scope(org):
        assert KnowledgeInputEvent.all_objects.filter(organization=org).count() == 1
