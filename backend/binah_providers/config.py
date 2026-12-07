"""The few deployment switches this app reads, resolved in one place.

Django settings supply the defaults under ``BINAH_PROVIDERS``; environment
variables override them so a container can be configured without a code change:

======================  =======================================  ================================
Setting                 Environment variable                     Default
======================  =======================================  ================================
secret key              ``BINAH_PROVIDER_SECRET_KEY``            none; required to store a key
autoregister            ``BINAH_PROVIDER_AUTOREGISTER``          ``true``
fetch timeout           ``BINAH_FETCH_TIMEOUT_SECONDS``          ``20``
fetch connect timeout   ``BINAH_FETCH_CONNECT_TIMEOUT_SECONDS``  ``5``
fetch body bound        ``BINAH_FETCH_MAX_BYTES``                ``3_000_000``
fetch redirects         ``BINAH_FETCH_MAX_REDIRECTS``            ``3``
fetch readable bound    ``BINAH_FETCH_MAX_TEXT_CHARS``           ``200_000``
fetch user agent        ``BINAH_FETCH_USER_AGENT``               ``BinahPageReader/1.0 ...``
======================  =======================================  ================================

Dreaming's switches are in :mod:`binah_providers.dreaming_config`.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from django.conf import settings

from .config_values import parse_bool_value, parse_float_value, parse_int_value
from .page_fetch import FetchPolicy

NAMESPACE = "BINAH_PROVIDERS"


def providers_setting(key: str, default: Any = None) -> Any:
    """One value from ``settings.BINAH_PROVIDERS``, or ``default``.

    A missing or non-mapping namespace is not an error: an app that has not been
    configured yet still imports and starts. It fails when a provider is
    actually needed, with a typed reason.
    """

    namespace = getattr(settings, NAMESPACE, None)
    if not isinstance(namespace, Mapping):
        return default
    return namespace.get(key, default)


def provider_secret_key() -> str:
    """The Fernet key used for provider API keys at rest.

    ``""`` when none is configured; encrypting or decrypting then raises
    :class:`~binah_providers.crypto.SecretBackendError` rather than storing a key
    in clear.
    """

    return str(
        os.environ.get("BINAH_PROVIDER_SECRET_KEY", "")
        or providers_setting("secret_key", "")
        or ""
    ).strip()


def autoregister_enabled() -> bool:
    """Whether ``AppConfig.ready`` should bind this app's ports to the consumer."""

    raw = os.environ.get("BINAH_PROVIDER_AUTOREGISTER", "")
    return parse_bool_value(
        raw if raw != "" else providers_setting("autoregister", True),
        name="BINAH_PROVIDER_AUTOREGISTER",
    )


def fetch_policy() -> FetchPolicy:
    """The deployment's page-fetch bounds."""

    defaults = FetchPolicy()
    timeout = _float_env("BINAH_FETCH_TIMEOUT_SECONDS", "timeout_seconds", defaults.timeout_seconds)
    connect = _float_env(
        "BINAH_FETCH_CONNECT_TIMEOUT_SECONDS",
        "connect_timeout_seconds",
        defaults.connect_timeout_seconds,
    )
    return FetchPolicy(
        timeout_seconds=timeout,
        connect_timeout_seconds=connect,
        max_bytes=_int_env("BINAH_FETCH_MAX_BYTES", "max_bytes", defaults.max_bytes),
        max_redirects=_int_env("BINAH_FETCH_MAX_REDIRECTS", "max_redirects", defaults.max_redirects),
        max_text_chars=_int_env(
            "BINAH_FETCH_MAX_TEXT_CHARS", "max_text_chars", defaults.max_text_chars
        ),
        user_agent=str(
            os.environ.get("BINAH_FETCH_USER_AGENT", "")
            or providers_setting("fetch_user_agent", defaults.user_agent)
        ),
    )


def _float_env(env_name: str, setting_name: str, default: float) -> float:
    raw = os.environ.get(env_name, "")
    if raw.strip():
        return parse_float_value(raw, name=env_name)
    return parse_float_value(providers_setting(setting_name, default), name=setting_name)


def _int_env(env_name: str, setting_name: str, default: int) -> int:
    raw = os.environ.get(env_name, "")
    if raw.strip():
        return parse_int_value(raw, name=env_name)
    return parse_int_value(providers_setting(setting_name, default), name=setting_name)


__all__ = [
    "NAMESPACE",
    "autoregister_enabled",
    "fetch_policy",
    "provider_secret_key",
    "providers_setting",
]
