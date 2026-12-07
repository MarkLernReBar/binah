"""Shared arrangements for this app's suite: a bound organization and recording ports.

TWO INSTRUMENTS, TWO BLIND SPOTS, BOTH USED. ``tenancy.context.organization_scope``
sets the ambient organization the scoped managers and the trusted-context check
read; ``users.access_roles.organization_bound`` binds ``app.org_id`` for the
Postgres policy. Neither covers the other, so a test that needs a real scope opens
both through :func:`organization_test_scope` rather than picking one and assuming
the other.

THE RECORDING PORTS ARE NOT A PRODUCT PATH. They stand in for the Organization
Knowledge owner while that package is mid-extraction. Every call is recorded so a
test can assert the exact envelope this boundary produced, and no test asserts
anything about a store: what a real store does with an envelope belongs to the
owner's own suite.
"""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping

from django.test import TestCase
from django.utils import timezone

from knowledge_inputs import ports
from knowledge_inputs.service import (
    InputRequestContext,
    declare_input_binding,
    declare_output_binding,
    read_outputs,
    submit_input,
)
from tenancy.context import organization_scope
from users.access_roles import organization_bound
from users.tests.factories import make_member


@contextlib.contextmanager
def organization_test_scope(organization: Any) -> Iterator[None]:
    """Ambient organization plus the database bind, restored on exit."""

    with organization_scope(organization=organization):
        with organization_bound(organization.id):
            yield


@dataclass
class RecordingIntake:
    """A stand-in intake delivery that returns canonical-shaped identities."""

    envelopes: list[dict[str, Any]] = field(default_factory=list)
    revision_id: uuid.UUID = field(default_factory=uuid.uuid4)
    knowledge_object_id: uuid.UUID = field(default_factory=uuid.uuid4)
    candidate_hash: str = "candidate-hash"
    evidence_hash: str = "evidence-hash"
    missing_revision: bool = False

    def __call__(self, envelope: Mapping[str, Any]) -> Mapping[str, Any]:
        self.envelopes.append(dict(envelope))
        if self.missing_revision:
            return {"knowledge_object_id": str(self.knowledge_object_id)}
        return {
            "revision_id": str(self.revision_id),
            "knowledge_object_id": str(self.knowledge_object_id),
            "candidate_hash": self.candidate_hash,
            "evidence_hash": self.evidence_hash,
        }

    @property
    def envelope_count(self) -> int:
        return len(self.envelopes)


@dataclass
class RecordingReader:
    """A stand-in governed read that returns pre-seeded rows and records requests."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    requests: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.requests.append(dict(request))
        return {"rows": [dict(row) for row in self.rows]}


INTERACTION_DECLARATION: dict[str, Any] = {
    "key": "call_transcript_intake",
    "version": "v1",
    "surface_key": "brain_training",
    "provider_keys": ["interaction_record_evidence"],
    "object_types": ["conversation_transcript"],
    "claim_types": ["decision_rationale", "next_step_stated"],
}

OUTPUT_DECLARATION: dict[str, Any] = {
    "key": "research_fact_read",
    "version": "v1",
    "surface_key": "brain_training",
    "output_kinds": ["accepted_fact", "grounded_brief", "typed_relationship"],
    "object_types": ["company_research", "contact_research"],
    "claim_types": ["research_context_fact"],
    "relationship_types": ["competes_with"],
    "grounding_provider_keys": ["research_record_evidence"],
}


class BoundOrganizationTestCase(TestCase):
    """One organization with an administrator, and recorders on every port.

    It lives here rather than in one test module so every module that needs the
    arrangement uses the same one, and no module imports another's test case (which
    is how a suite starts collecting its own subclasses twice).
    """

    def setUp(self):
        ports.clear_ports_for_tests()
        self.addCleanup(ports.clear_ports_for_tests)
        self.organization, self.admin_user, _profile, _membership = make_member(role="admin")
        self.intake = RecordingIntake()
        ports.register_intake_delivery(self.intake)
        self.reader = RecordingReader()
        for kind in ("accepted_fact", "grounded_brief", "typed_relationship"):
            ports.register_output_reader(kind, self.reader)

    # -- helpers -----------------------------------------------------------

    def system_context(self, action: str, *, actor: str = "admin", purpose: str = "test") -> InputRequestContext:
        return InputRequestContext.from_system_principal(
            organization=self.organization,
            actor_id=f"system:{actor}",
            action=action,
            purpose=purpose,
            request_id=f"{action}:{uuid.uuid4()}",
        )

    def declare(self, payload=None, *, reason: str = "") -> dict[str, Any]:
        with organization_test_scope(self.organization):
            return declare_input_binding(
                self.system_context("declare"),
                payload or INTERACTION_DECLARATION,
                reason=reason,
            )

    def declare_output(self, payload=None) -> dict[str, Any]:
        with organization_test_scope(self.organization):
            return declare_output_binding(
                self.system_context("declare"),
                payload or OUTPUT_DECLARATION,
            )

    def submit(self, **overrides) -> dict[str, Any]:
        body = {
            "binding_key": "call_transcript_intake",
            "provider_key": "interaction_record_evidence",
            "object_type": "conversation_transcript",
            "claim_type": "decision_rationale",
            "source_ref": "transcript:1",
            "payload": {"text": "They asked for pricing before June."},
            "observed_at": timezone.now(),
            "idempotency_key": "submission-1",
            **overrides,
        }
        with organization_test_scope(self.organization):
            return submit_input(self.system_context("submit", actor="submitter"), **body)

    def read(self, **overrides) -> dict[str, Any]:
        body = {"binding_key": "research_fact_read", "kind": "accepted_fact", **overrides}
        with organization_test_scope(self.organization):
            return read_outputs(self.system_context("read", actor="reader"), **body)


__all__ = [
    "BoundOrganizationTestCase",
    "INTERACTION_DECLARATION",
    "OUTPUT_DECLARATION",
    "RecordingIntake",
    "RecordingReader",
    "organization_test_scope",
]
