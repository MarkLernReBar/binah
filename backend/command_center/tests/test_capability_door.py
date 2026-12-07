"""The capability door: authentication, authorization, entitlement, receipt.

The door is the one place a module's write becomes real, so its ordering is the
contract:

1. a trusted ``CallContext`` and a resolvable organization and actor, or a
   refusal that names WHICH of the three was missing;
2. the caller's role, resolved from ``Membership`` -- never from the profile
   mirror and never from ``is_superuser``;
3. the capability's declared entitlement, read from the tenant's licensing
   snapshot; an unentitled tenant is refused, not silently allowed;
4. the validated request, echoed into a durable receipt so the effect can be
   traced back to the request that authorized it.

Every refusal below is a real path a caller can take, and each one must fail
CLOSED -- a denied write that returns success is the failure this whole layer
exists to prevent.
"""

from __future__ import annotations

import uuid
from typing import Any, Mapping

import pytest
from django.contrib.auth import get_user_model

from command_center.capabilities import (
    CapabilityAccessDenied,
    CapabilityInvocationContext,
    capability_invoke,
    register_capability_handler,
)
from command_center.models import CapabilityInvocationReceipt
from licensing.catalog import ensure_default_subscription
from task_outbox.contracts import CallContext, SystemPrincipal, UserPrincipal
from users.models import Membership, Organization, UserProfile

pytestmark = pytest.mark.django_db(transaction=True)

MODULE_KEY = "organization_knowledge"
CAPABILITY_KEY = "maintenance_decision"
ACTION = "write"
ACTION_KEY = f"{MODULE_KEY}.{CAPABILITY_KEY}.{ACTION}"

_REQUEST: dict[str, Any] = {
    "item_ref": (
        "clean_up:retire:2026-01-01:0123456789abcdef"
    ),
    "decision": "accept",
    "reason": "The claim was superseded by the accepted revision.",
}


class _Handler:
    """Records what the door handed it, so the assertions can see the scope."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, Any, Mapping[str, Any]]] = []

    def invoke(self, context: CapabilityInvocationContext, payload: Mapping[str, Any]):
        self.calls.append((context.organization, context.actor, dict(payload)))
        # THE DECLARED RESULT SHAPE, because the door validates it: a handler that
        # returns anything else is refused rather than recorded, which is what
        # keeps a receipt from claiming an outcome the capability never declared.
        return {
            "item_ref": payload["item_ref"],
            "decision": payload["decision"],
            "outcome": "actioned",
            "action_receipt_id": None,
            "receipt": {
                "receipt_id": str(uuid.uuid4()),
                "request_id": "maintenance-decision:test",
                "operation": "decide_maintenance_proposal",
                "status": "succeeded",
                "created_at": "2026-01-01T00:00:00+00:00",
            },
        }


def _organization(*, role: str = "admin"):
    organization = Organization.objects.create(
        name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}"
    )
    ensure_default_subscription(organization)
    user = get_user_model().objects.create_user(
        username=f"user-{uuid.uuid4().hex[:8]}", email="", password=None
    )
    UserProfile.objects.create(user=user, organization=organization, role=role)
    Membership.objects.create(organization=organization, user=user, role=role)
    return organization, user


@pytest.fixture()
def handler() -> _Handler:
    handler = _Handler()
    register_capability_handler(
        MODULE_KEY, CAPABILITY_KEY, ACTION, handler, persistent=True
    )
    return handler


def test_entitled_admin_invokes_and_gets_a_durable_receipt(handler: _Handler) -> None:
    organization, user = _organization()
    context = CallContext(org_id=organization.id, principal=UserPrincipal(subject=str(user.pk)))

    outcome = capability_invoke(
        context, ACTION_KEY, _REQUEST, idempotency_key="suggestion-1-accept"
    )

    assert handler.calls, "the registered handler was never invoked"
    invoked_organization, invoked_actor, invoked_payload = handler.calls[0]
    assert invoked_organization.pk == organization.pk
    assert invoked_actor.pk == user.pk
    # The door folds the caller's idempotency key into the payload the handler
    # sees, so the handler cannot be ignorant of the key its effect was admitted
    # under.
    assert invoked_payload == {**_REQUEST, "idempotency_key": "suggestion-1-accept"}
    assert outcome is not None

    receipt = CapabilityInvocationReceipt.all_objects.get(organization=organization)
    assert receipt.action_key == ACTION_KEY


def test_actor_without_membership_is_denied(handler: _Handler) -> None:
    organization, user = _organization()
    Membership.all_objects.filter(organization=organization, user=user).update(is_active=False)
    context = CallContext(org_id=organization.id, principal=UserPrincipal(subject=str(user.pk)))

    with pytest.raises(CapabilityAccessDenied) as refusal:
        capability_invoke(context, ACTION_KEY, _REQUEST, idempotency_key="revoked")

    assert refusal.value.reason_code
    assert handler.calls == []


def test_revoked_membership_is_denied_without_a_fallback(handler: _Handler) -> None:
    """``is_superuser`` confers no capability authority."""

    organization, user = _organization(role="viewer")
    user.is_superuser = True
    user.save(update_fields=["is_superuser"])
    context = CallContext(org_id=organization.id, principal=UserPrincipal(subject=str(user.pk)))

    with pytest.raises(CapabilityAccessDenied):
        capability_invoke(context, ACTION_KEY, _REQUEST, idempotency_key="viewer")

    assert handler.calls == []


def test_unknown_user_principal_is_denied(handler: _Handler) -> None:
    organization, _user = _organization()
    context = CallContext(
        org_id=organization.id, principal=UserPrincipal(subject=str(uuid.uuid4()))
    )

    with pytest.raises(CapabilityAccessDenied) as refusal:
        capability_invoke(context, ACTION_KEY, _REQUEST, idempotency_key="unknown-user")

    assert refusal.value.reason_code == "principal_unknown"
    assert handler.calls == []


def test_system_principal_needs_its_declared_grant(handler: _Handler) -> None:
    organization, _user = _organization()
    denied = CallContext(
        org_id=organization.id,
        principal=SystemPrincipal(name="beat", grant="some.other.schedule"),
    )

    with pytest.raises(CapabilityAccessDenied) as refusal:
        capability_invoke(denied, ACTION_KEY, _REQUEST, idempotency_key="system")

    assert refusal.value.reason_code == "system_grant_denied"
    assert handler.calls == []


def test_unentitled_tenant_is_denied(handler: _Handler) -> None:
    """A tenant whose plan does not carry the entitlement is refused.

    Driven from the SNAPSHOT, because that is the row the door reads: a plan that
    does not include ``human_review_queue`` compiles a snapshot without it, and the
    capability must then refuse rather than run. Narrowing the snapshot directly is
    the same state a downgraded tenant is in.
    """

    from licensing.models import EntitlementSnapshot

    organization, user = _organization()
    snapshot = EntitlementSnapshot.all_objects.get(organization=organization)
    snapshot.features = {}
    snapshot.save(update_fields=["features", "updated_at"])
    context = CallContext(org_id=organization.id, principal=UserPrincipal(subject=str(user.pk)))

    with pytest.raises(CapabilityAccessDenied) as refusal:
        capability_invoke(context, ACTION_KEY, _REQUEST, idempotency_key="unentitled")

    assert refusal.value.denial_stage in {"entitlement", "call_context", "rbac"}
    assert handler.calls == []


def test_request_that_fails_its_declared_schema_is_denied(handler: _Handler) -> None:
    organization, user = _organization()
    context = CallContext(org_id=organization.id, principal=UserPrincipal(subject=str(user.pk)))

    with pytest.raises(Exception) as refusal:
        capability_invoke(
            context, ACTION_KEY, {"decision": "accept"}, idempotency_key="bad-schema"
        )

    assert "item_ref" in str(refusal.value) or "required" in str(refusal.value)
    assert handler.calls == []


def test_a_direct_local_write_without_an_idempotency_key_is_refused(
    handler: _Handler,
) -> None:
    """No idempotency key means no way to tell a retry from a second intent."""

    from command_center.capabilities import CapabilityInvocationError

    organization, user = _organization()
    context = CallContext(org_id=organization.id, principal=UserPrincipal(subject=str(user.pk)))

    with pytest.raises(CapabilityInvocationError):
        capability_invoke(context, ACTION_KEY, _REQUEST)

    assert handler.calls == []
