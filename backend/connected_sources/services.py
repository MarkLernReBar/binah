"""Connection lifecycle: create, list, re-key, enable/disable, serialize.

Everything here is tenant-scoped storage work with no provider call and no review
write, so it is the part of the surface that must be correct even when the
adapters are unreachable:

* the credential is sealed before it is stored, and the row keeps only the
  ciphertext plus a fingerprint of it;
* ``share_with_workspace`` is REQUIRED at creation — the explicit consent that
  makes proposing a source's material into workspace review legitimate. No route
  in this app can create a source without it;
* ``model_assisted`` is a SEPARATE, optional consent to send material to the
  workspace's configured decision and extraction providers, which can incur
  charges. It defaults to false, is accepted at creation or by PATCH, and a
  source without it is classified by fixed rules only;
* a provider/locator pair is unique per workspace, so a double click cannot
  produce two connections pulling the same feed;
* the serializer exposes exactly the contract's fields. The credential is never
  in it, not even a prefix, and ``last_error`` is a stored safe code.
"""

from __future__ import annotations

import uuid
from typing import Any

from django.db import IntegrityError, transaction

from tenancy.connection_manager import current_tenant_db_alias

from . import integration, secrets
from .errors import SourceConflict, SourceNotFound, SourceValidationError
from .models import SourceConnection
from .scope import bind_organization

#: Contract fields, in the contract's order. The serializer below builds exactly
#: this set: a field added to the model and not here must be a deliberate change.
CONNECTION_FIELDS: tuple[str, ...] = (
    "id",
    "provider",
    "locator",
    "label",
    "enabled",
    "share_with_workspace",
    "model_assisted",
    "last_status",
    "last_count",
    "last_synced_at",
    "last_error",
    "model_state",
    "model_reason",
)

#: The sentence a client must show next to the model-assisted opt-in. It lives
#: here as well as in the UI so the server's own copy of the consent cannot drift
#: from what the operator was told.
MODEL_ASSIST_CONSENT = (
    "Model assistance is off unless you turn it on. When it is on, the text of "
    "items from this source is sent to your workspace's configured decision and "
    "extraction providers, which can incur charges. Only public material you have "
    "already chosen to share with workspace review is sent, and everything stays "
    "a proposal for a person to approve."
)

_UNSET = object()


def _unscoped(model: Any) -> Any:
    return model.all_objects


def serialize_connection(row: SourceConnection) -> dict[str, Any]:
    """The wire shape of one connection. Never includes a credential."""

    payload = {
        "id": str(row.id),
        "provider": row.provider,
        "locator": row.locator,
        "label": row.label,
        "enabled": bool(row.enabled),
        "share_with_workspace": bool(row.share_with_workspace),
        "model_assisted": bool(row.model_assisted),
        "last_status": row.last_status,
        "last_count": int(row.last_count),
        "last_synced_at": (
            row.last_synced_at.isoformat() if row.last_synced_at is not None else None
        ),
        "last_error": row.last_error or "",
        "model_state": row.model_state or "",
        "model_reason": row.model_reason or "",
    }
    return {key: payload[key] for key in CONNECTION_FIELDS}


def list_connections(
    organization_id: Any, *, using: str | None = None
) -> list[SourceConnection]:
    alias = using or current_tenant_db_alias()
    with transaction.atomic(using=alias):
        bind_organization(organization_id, using=alias)
        return list(
            _unscoped(SourceConnection)
            .using(alias)
            .filter(organization_id=organization_id)
            .order_by("-created_at")
        )


def get_connection(
    organization_id: Any, connection_id: Any, *, using: str | None = None
) -> SourceConnection | None:
    alias = using or current_tenant_db_alias()
    with transaction.atomic(using=alias):
        bind_organization(organization_id, using=alias)
        return (
            _unscoped(SourceConnection)
            .using(alias)
            .filter(organization_id=organization_id, id=connection_id)
            .first()
        )


def create_connection(
    *,
    organization_id: Any,
    provider: Any,
    locator: Any,
    label: Any = "",
    token: Any = "",
    share_with_workspace: Any = False,
    model_assisted: Any = False,
    created_by: str = "",
    using: str | None = None,
) -> SourceConnection:
    """Store one connection, after the adapter has accepted the locator.

    ``share_with_workspace`` must be exactly ``True``: consent is the basis for
    proposing this material into the workspace's review queue, and a source whose
    consent is absent or untyped would be material shared by accident.
    """

    if share_with_workspace is not True:
        raise SourceValidationError(
            "sharing this source's material with workspace review must be "
            "explicitly confirmed"
        )
    if not isinstance(model_assisted, bool):
        raise SourceValidationError("model_assisted must be true or false")
    provider_key, normalized_locator = integration.normalize_locator(provider, locator)
    ciphertext, fingerprint = secrets.seal(token)
    alias = using or current_tenant_db_alias()
    with transaction.atomic(using=alias):
        bind_organization(organization_id, using=alias)
        existing = (
            _unscoped(SourceConnection)
            .using(alias)
            .filter(
                organization_id=organization_id,
                provider=provider_key,
                locator=normalized_locator,
            )
            .exists()
        )
        if existing:
            raise SourceConflict(
                "a source for that provider and locator already exists in this workspace"
            )
        try:
            row = _unscoped(SourceConnection).using(alias).create(
                organization_id=organization_id,
                provider=provider_key,
                locator=normalized_locator,
                label=str(label or "").strip()[:120] or normalized_locator[:120],
                enabled=True,
                share_with_workspace=True,
                model_assisted=bool(model_assisted),
                token_ciphertext=ciphertext,
                token_fingerprint=fingerprint,
                cursor={},
                last_status=SourceConnection.Status.NEVER,
                created_by=str(created_by or "")[:255],
            )
        except IntegrityError as exc:  # concurrent create of the same pair
            raise SourceConflict(
                "a source for that provider and locator already exists in this workspace"
            ) from exc
    return row


def update_connection(
    *,
    organization_id: Any,
    connection_id: Any,
    enabled: Any = _UNSET,
    token: Any = _UNSET,
    model_assisted: Any = _UNSET,
    using: str | None = None,
) -> SourceConnection:
    """Turn a source on/off, replace its credential, or set model assistance.

    Exactly one of the three, so a PATCH cannot change two consents at once and
    leave the caller unsure which one was recorded.
    """

    provided = [value is not _UNSET for value in (enabled, token, model_assisted)]
    if sum(provided) != 1:
        raise SourceValidationError(
            "exactly one of enabled, token or model_assisted must be provided"
        )
    if enabled is not _UNSET and not isinstance(enabled, bool):
        raise SourceValidationError("enabled must be true or false")
    if model_assisted is not _UNSET and not isinstance(model_assisted, bool):
        raise SourceValidationError("model_assisted must be true or false")
    try:
        connection_uuid = uuid.UUID(str(connection_id))
    except (TypeError, ValueError) as exc:
        raise SourceNotFound("that source does not exist in this workspace") from exc

    ciphertext = fingerprint = None
    if token is not _UNSET:
        ciphertext, fingerprint = secrets.seal(token)

    alias = using or current_tenant_db_alias()
    with transaction.atomic(using=alias):
        bind_organization(organization_id, using=alias)
        row = (
            _unscoped(SourceConnection)
            .using(alias)
            .select_for_update()
            .filter(organization_id=organization_id, id=connection_uuid)
            .first()
        )
        if row is None:
            raise SourceNotFound("that source does not exist in this workspace")
        fields: list[str] = []
        if enabled is not _UNSET:
            row.enabled = bool(enabled)
            fields.append("enabled")
        if model_assisted is not _UNSET:
            row.model_assisted = bool(model_assisted)
            # The previous run's model outcome describes the previous setting.
            row.model_state = ""
            row.model_reason = ""
            fields.extend(["model_assisted", "model_state", "model_reason"])
        if ciphertext is not None:
            row.token_ciphertext = ciphertext
            row.token_fingerprint = fingerprint or ""
            # The previous failure was about the previous credential; it is no
            # longer evidence about this one.
            row.last_error = ""
            fields.extend(["token_ciphertext", "token_fingerprint", "last_error"])
        fields.append("updated_at")
        row.save(update_fields=fields)
    return row


__all__ = [
    "CONNECTION_FIELDS",
    "MODEL_ASSIST_CONSENT",
    "create_connection",
    "get_connection",
    "list_connections",
    "serialize_connection",
    "update_connection",
]
