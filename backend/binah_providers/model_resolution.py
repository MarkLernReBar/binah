"""Resolve one organization's model, or say plainly why it cannot be resolved.

This is the whole of "real model resolution": read the organization's provider
row, check that it is enabled and complete, pick the model for the task class,
derive the base URL the provider implies, and hand back the key. There is no
ambient fallback — no process-wide ``OPENAI_API_KEY`` and no default model when
the organization has not configured one. An unconfigured workspace produces no
model run, which is the deterministic, cost-safe outcome.

The reason codes are stable strings, safe to log and to show:
``provider_settings_missing``, ``provider_disabled``, ``provider_unsupported``,
``model_missing``, ``model_unsupported``, ``provider_key_missing``,
``provider_key_unreadable``, ``provider_base_url_missing``,
``task_class_missing``, ``task_class_unknown``.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from .contracts import (
    ALL_PROVIDER_MODEL_PREFIXES,
    OPENROUTER_DEFAULT_BASE_URL,
    OWN_PROVIDER_MODEL_PREFIXES,
    AgentTaskClass,
    AgentTaskClassError,
    CompletionEndpoint,
    ProviderConfig,
    ProviderConfigError,
    ProviderKind,
    coerce_agent_task_class,
    openai_model_name,
    openrouter_host,
)
from .models import ProviderSettings

#: The product's name for "the model this workspace configured". The knowledge
#: surface shows it in a sentence, so it is configurable rather than hard-coded.
DEFAULT_SUBJECT = "The assistant"


def organization_id_of(organization: Any) -> uuid.UUID | None:
    """The organization's id where it parses as a UUID, otherwise ``None``.

    A value that is not an organization cannot reach an organization-scoped row,
    so callers treat ``None`` as "no configuration" rather than raising.
    """

    if organization is None:
        return None
    candidate = organization if isinstance(organization, uuid.UUID) else None
    if candidate is None:
        raw = getattr(organization, "id", None)
        if raw is None:
            raw = getattr(organization, "pk", None)
        if raw is None and isinstance(organization, str):
            raw = organization
        try:
            candidate = uuid.UUID(str(raw))
        except (TypeError, ValueError, AttributeError):
            return None
    return candidate


def settings_row(organization: Any, *, using: str | None = None) -> ProviderSettings | None:
    """The organization's provider row, or ``None`` when it has none."""

    identity = organization_id_of(organization)
    if identity is None:
        return None
    manager = ProviderSettings.objects
    if using:
        manager = manager.using(using)
    return manager.filter(organization_id=identity).first()


def provider_enabled(organization: Any, *, using: str | None = None) -> bool:
    """The enabled bit, without resolving a model or a credential."""

    row = settings_row(organization, using=using)
    return bool(row is not None and row.is_enabled)


def require_provider_config(
    organization: Any,
    *,
    task_class: AgentTaskClass | str = AgentTaskClass.COMPLEX,
    using: str | None = None,
) -> ProviderConfig:
    """The organization's complete provider configuration, or a typed refusal."""

    try:
        resolved_task_class = coerce_agent_task_class(task_class, required=True)
    except AgentTaskClassError as exc:
        raise ProviderConfigError(exc.reason_code, str(exc)) from exc
    assert resolved_task_class is not None  # required=True guarantees it

    row = settings_row(organization, using=using)
    if row is None:
        raise ProviderConfigError(
            "provider_settings_missing", "Organization AI provider settings are missing."
        )
    if not row.is_enabled:
        raise ProviderConfigError(
            "provider_disabled", "Organization AI provider settings are disabled."
        )

    provider = str(row.provider or "").strip().lower()
    if ProviderKind.coerce(provider) is None:
        raise ProviderConfigError("provider_unsupported", "Organization AI provider is unsupported.")

    raw_model = row.effective_model(resolved_task_class.value)
    simple_model = str(row.simple_model or "").strip()
    model_fallback_from_blank = (
        resolved_task_class is AgentTaskClass.SIMPLE and not simple_model
    )
    model = str(raw_model or "").strip()
    if not model:
        raise ProviderConfigError(
            "model_missing", "Organization AI provider model is not configured."
        )
    allowed = OWN_PROVIDER_MODEL_PREFIXES.get(provider, ())
    foreign = tuple(prefix for prefix in ALL_PROVIDER_MODEL_PREFIXES if prefix not in allowed)
    if model.lower().startswith(foreign):
        raise ProviderConfigError(
            "model_unsupported", "Organization AI provider model is incompatible."
        )

    if not row.has_api_key:
        raise ProviderConfigError(
            "provider_key_missing",
            "Organization AI provider is enabled but has no API key.",
        )
    from .crypto import SecretBackendError

    try:
        api_key = row.get_api_key()
    except SecretBackendError as exc:
        raise ProviderConfigError(
            "provider_key_unreadable", "Organization AI provider key cannot be read."
        ) from exc
    if not api_key:
        raise ProviderConfigError(
            "provider_key_missing",
            "Organization AI provider is enabled but has no API key.",
        )

    api_base_url = str(row.api_base_url or "").strip()
    if provider == ProviderKind.OPENROUTER.value and not api_base_url:
        api_base_url = OPENROUTER_DEFAULT_BASE_URL
    if (
        provider == ProviderKind.OPENAI.value
        and not api_base_url
        and api_key.startswith("sk-or-")
    ):
        api_base_url = OPENROUTER_DEFAULT_BASE_URL
    if provider in {ProviderKind.NEBIUS.value, ProviderKind.OPENAI_COMPATIBLE.value} and not api_base_url:
        raise ProviderConfigError(
            "provider_base_url_missing",
            "Organization AI provider is enabled but has no API base URL.",
        )

    return ProviderConfig(
        provider=provider,
        model=model,
        api_key=api_key,
        api_base_url=api_base_url,
        task_class=resolved_task_class,
        model_fallback_from_blank=model_fallback_from_blank,
    )


def resolve_provider_config(
    organization: Any = None,
    *,
    task_class: AgentTaskClass | str = AgentTaskClass.COMPLEX,
    using: str | None = None,
) -> ProviderConfig | None:
    """The configuration, or ``None`` only for "not configured" and "switched off"."""

    try:
        return require_provider_config(organization, task_class=task_class, using=using)
    except ProviderConfigError as exc:
        if exc.reason_code in {"provider_settings_missing", "provider_disabled"}:
            return None
        raise


def resolve_completion_endpoint(
    organization: Any,
    *,
    subject: str = DEFAULT_SUBJECT,
    using: str | None = None,
) -> tuple[CompletionEndpoint | None, str]:
    """An OpenAI-shaped endpoint for the organization's own model, or the reason.

    A provider that cannot serve an OpenAI-shaped request (Google, Anthropic
    without a compatible base URL) answers plainly instead of being handed to a
    caller that would fail on the first request.
    """

    try:
        config = resolve_provider_config(
            organization, task_class=AgentTaskClass.SIMPLE, using=using
        )
    except ProviderConfigError as exc:
        return None, f"{subject}'s model is not configured ({exc.reason_code})."
    if config is None or not config.api_key:
        return None, f"{subject}'s model is not switched on for this workspace."

    provider = str(config.provider or "").strip().lower()
    base_url = str(config.openai_compatible_base_url or "").strip()
    if provider == ProviderKind.OPENROUTER.value and not openrouter_host(base_url):
        base_url = OPENROUTER_DEFAULT_BASE_URL
    if provider in {ProviderKind.GOOGLE.value, ProviderKind.ANTHROPIC.value} and not base_url:
        return None, "Quick suggestions are not available on this provider yet."
    if provider != ProviderKind.OPENAI.value and not base_url:
        return None, "Quick suggestions are not available on this provider yet."

    model = str(config.deepagents_model or "")
    if provider in {ProviderKind.OPENAI.value, ProviderKind.OPENROUTER.value}:
        model = openai_model_name(
            model,
            base_url=base_url,
            force_openrouter=provider == ProviderKind.OPENROUTER.value,
        )
    return (
        CompletionEndpoint(
            provider=provider,
            api_key=str(config.api_key),
            base_url=base_url,
            model=model,
        ),
        "",
    )


def save_provider_settings(
    organization: Any,
    *,
    provider: str,
    model: str,
    api_key: str | None = None,
    simple_model: str = "",
    api_base_url: str = "",
    is_enabled: bool = True,
    using: str | None = None,
) -> ProviderSettings:
    """Create or update one organization's provider row, encrypting the key.

    ``api_key=None`` leaves an existing key untouched; ``api_key=""`` clears it.
    The row is validated before it is saved, so an enabled row without a model
    or key cannot be written.
    """

    identity = organization_id_of(organization)
    if identity is None:
        raise ProviderConfigError(
            "provider_settings_missing", "An organization id is required to save provider settings."
        )
    kind = ProviderKind.coerce(provider)
    if kind is None:
        raise ProviderConfigError("provider_unsupported", "Organization AI provider is unsupported.")

    manager = ProviderSettings.objects
    if using:
        manager = manager.using(using)
    row = manager.filter(organization_id=identity).first() or ProviderSettings(
        organization_id=identity
    )
    row.provider = kind.value
    row.model = str(model or "").strip()
    row.simple_model = str(simple_model or "").strip()
    row.api_base_url = str(api_base_url or "").strip()
    row.is_enabled = bool(is_enabled)
    if api_key is not None:
        row.set_api_key(api_key)
    if row.is_enabled and not row.effective_model("complex"):
        raise ProviderConfigError("model_missing", "A model is required to enable a provider.")
    if using:
        row.save(using=using)
    else:
        row.save()
    return row


def provider_status(organization: Any, *, using: str | None = None) -> Mapping[str, Any]:
    """A secret-free summary for a status view or a support answer."""

    row = settings_row(organization, using=using)
    if row is None:
        return {"configured": False, "reason": "provider_settings_missing"}
    try:
        resolve_provider_config(organization, using=using)
    except ProviderConfigError as exc:
        return {
            "configured": bool(row.has_api_key),
            "enabled": bool(row.is_enabled),
            "provider": row.provider,
            "model": row.model,
            "has_key": bool(row.has_api_key),
            "reason": exc.reason_code,
        }
    return {
        "configured": True,
        "enabled": bool(row.is_enabled),
        "provider": row.provider,
        "model": row.model,
        "has_key": bool(row.has_api_key),
        "reason": "",
    }


#: Prefixes re-exported so callers need one import for the tables above.
PROVIDER_MODEL_OWN_PREFIXES = OWN_PROVIDER_MODEL_PREFIXES
PROVIDER_MODEL_ALL_PROVIDERS = ALL_PROVIDER_MODEL_PREFIXES


__all__ = [
    "DEFAULT_SUBJECT",
    "organization_id_of",
    "provider_enabled",
    "provider_status",
    "require_provider_config",
    "resolve_completion_endpoint",
    "resolve_provider_config",
    "save_provider_settings",
    "settings_row",
]
