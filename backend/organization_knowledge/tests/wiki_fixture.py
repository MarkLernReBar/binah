"""Contract coverage for the governed wiki read surface (Phase 2 slice 2.2)."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.test import TransactionTestCase, override_settings
from django.utils import timezone as tz

from rest_framework.test import APIClient
from tenancy.context import clear_current_organization, set_current_organization_id
from users.models import Membership, Organization, User, UserProfile

from organization_knowledge import wiki
from organization_knowledge.graph_snapshot import build_snapshot
from organization_knowledge.lifecycle import compile_candidate, publish_accepted
from organization_knowledge.models import (
    AcceptedKnowledgeInvalidation,
    AcceptedKnowledgeRevision,
    KnowledgeAccessReceipt,
    KnowledgeCandidate,
    KnowledgeTombstone,
)
from organization_knowledge.registries import (
    AcceptanceAuthorityContract,
    AcceptedPublisherContract,
    ClaimTypeContract,
    OrganizationKnowledgeRegistry,
    OrganizationRegistryConfiguration,
    RegistryContribution,
)
from organization_knowledge.services import (
    KnowledgeNotFound,
    KnowledgeRequestContext,
    KnowledgeServiceError,
    READ_PERMISSION,
    WRITE_PERMISSION,
    publish,
)
from organization_knowledge.wiki import (
    NEIGHBORHOOD_MAX_DEPTH,
    _unique_subject_slugs,
    graph_neighborhood,
    propose_correction,
    subject_slug_for,
    wiki_backlinks,
    wiki_index,
    wiki_page,
)

ENTITY_KEY = "entity:account:acct-1"
CONCEPT_KEY = "claim_type:account_state"


class WikiFixtureMixin:
    def setUp(self):
        suffix = uuid.uuid4().hex[:8]
        self.organization = Organization.objects.create(
            name="Wiki", slug=f"wiki-{suffix}"
        )
        self.other_organization = Organization.objects.create(
            name="Wiki Other", slug=f"wiki-other-{suffix}"
        )
        set_current_organization_id(self.organization.id)
        self.now = tz.now()
        self.registry = OrganizationKnowledgeRegistry()
        self.registry.register(
            RegistryContribution(
                claim_types=(
                    ClaimTypeContract(
                        "account_state", "v1", "low", "organization_knowledge"
                    ),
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
            )
        )
        self.configuration = OrganizationRegistryConfiguration(
            organization_id=str(self.organization.id),
            publisher_keys=("accepted_account_publisher",),
            authority_keys=("account_state_policy",),
            observer_keys=(),
            version_pins=(
                ("accepted_account_publisher", "v1"),
                ("account_state_policy", "v1"),
            ),
        )

    def tearDown(self):
        clear_current_organization()

    def _assert_neighborhood_invariants(self, result, root_key: str) -> set[str]:
        """No disconnected nodes, no dangling edges, no duplicate edges."""

        node_keys = {row["subject_key"] for row in result["neighborhood"]["nodes"]}
        edges = result["neighborhood"]["edges"]
        self.assertEqual(
            len(edges),
            len(
                {
                    (edge["source"], edge["target"], edge["relationship_type"])
                    for edge in edges
                }
            ),
        )
        endpoint_keys = {
            edge["source"] for edge in edges
        } | {edge["target"] for edge in edges}
        self.assertTrue(
            endpoint_keys <= node_keys,
            edges,
        )
        disconnected = node_keys - {root_key} - endpoint_keys
        self.assertFalse(
            disconnected, f"disconnected nodes: {sorted(disconnected)}"
        )
        return node_keys

    def context(self, *, read=False, organization=None, request_id=None):
        organization = organization or self.organization
        set_current_organization_id(organization.id)
        return KnowledgeRequestContext.from_system_principal(
            organization=organization,
            actor_id="system:wiki-contract-tests",
            permission_scope=(READ_PERMISSION if read else WRITE_PERMISSION,),
            purpose="wiki contract test",
            request_id=request_id or str(uuid.uuid4()),
            system_actor_reason="deterministic wiki contract test",
        )

    def accept(self, source_ref: str, *, display_name: str):
        return self.accept_shaped(
            source_ref,
            compiled_payload={"name": display_name},
            intake_payload={"name": display_name, "text": f"{display_name} is active"},
        )

    def accept_shaped(
        self,
        source_ref: str,
        *,
        compiled_payload: dict,
        compiled_subject_ref: str | None = None,
        intake_payload: dict | None = None,
    ):
        intake = publish(
            self.context(),
            provider_key="crm",
            object_type="account",
            source_ref=source_ref,
            payload=intake_payload or {"text": "intake only"},
            observed_at=self.now,
            idempotency_key=str(uuid.uuid4()),
        )
        subject_ref = (
            compiled_subject_ref if compiled_subject_ref is not None else source_ref
        )
        candidate = compile_candidate(
            self.context(),
            source_revision_id=intake["revision_id"],
            compiler_key="account_candidate_compiler",
            compiler_version="v1",
            compiler_kind="deterministic",
            compiler=lambda request: {
                "claim_type": "account_state",
                "subject_ref": subject_ref,
                "payload": compiled_payload,
                "epistemic_class": "observed",
                "derivation": {"rule": "copy_verified_state"},
            },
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

    def relate(self, source, target, relationship_type="supported_by", evidence=None):
        from organization_knowledge.models import AcceptedKnowledgeRelationship

        return AcceptedKnowledgeRelationship.all_objects.create(
            organization=self.organization,
            source_projection_id=uuid.UUID(source["projection_id"]),
            target_projection_id=uuid.UUID(target["projection_id"]),
            relationship_type=relationship_type,
            evidence_revision_id=(
                uuid.UUID(evidence["accepted_revision_id"]) if evidence else None
            ),
        )

    def build(self):
        return build_snapshot(self.context(), as_of=self.now)

    def _accept_twice_and_invalidate_first(self):
        """Two revisions on one subject; the superseded one is invalidated."""

        self.accept("acct-1", display_name="Acme")
        accepted = self.accept("acct-1", display_name="Acme Two")
        tombstone = KnowledgeTombstone.all_objects.create(
            organization=self.organization,
            provider_key="crm",
            source_ref="acct-1",
            reason="source deleted",
            idempotency_key=str(uuid.uuid4()),
            request_hash="r" * 64,
        )
        first_revision = (
            AcceptedKnowledgeRevision.all_objects.filter(
                organization=self.organization,
                projection_id=uuid.UUID(accepted["projection_id"]),
            )
            .order_by("revision_number")
            .first()
        )
        self.assertIsNotNone(first_revision)
        self.assertNotEqual(
            first_revision.id, uuid.UUID(accepted["accepted_revision_id"])
        )
        AcceptedKnowledgeInvalidation.all_objects.create(
            organization=self.organization,
            tombstone=tombstone,
            revision=first_revision,
            reason="source deleted",
        )
        return first_revision

    def index_keys(self) -> list[str]:
        page = wiki_index(self.context(read=True))
        return sorted(row["subject_key"] for row in page["subjects"])



def _make_user(org: Organization, username: str, role: str, *, full_name: str = "") -> User:
    suffix = uuid.uuid4().hex[:6]
    user = User.objects.create_user(
        username=f"{username}-{suffix}",
        email=f"{username}-{suffix}@example.com",
        password="pw",
    )
    if full_name:
        parts = full_name.split(" ", 1)
        user.first_name = parts[0]
        user.last_name = parts[1] if len(parts) > 1 else ""
        user.save(update_fields=["first_name", "last_name"])
    UserProfile.objects.create(user=user, organization=org, role=role)
    Membership.objects.create(
        user=user,
        organization=org,
        role=role,
        is_active=True,
    )
    return user

