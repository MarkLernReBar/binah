"""Provider API keys at rest: one authenticated cipher, one configured key.

An organization's provider key is the most sensitive value this layer holds. It
is stored only as a Fernet token, keyed by ``BINAH_PROVIDER_SECRET_KEY``. There
is no plaintext fallback and no "store it unencrypted when no key is
configured": a deployment without a key refuses to save a key, and a token that
cannot be read raises rather than answering ``""`` (which would look like "this
workspace has no key" and silently disable every model run).

Fernet is AES-128-CBC with an HMAC-SHA256 tag, so a truncated or edited token is
detected instead of decrypted into a wrong value.
"""

from __future__ import annotations

from typing import Any

from .config import provider_secret_key


class SecretBackendError(RuntimeError):
    """The secret key is missing, invalid, or the token cannot be read."""


class SecretBackendUnavailable(SecretBackendError):
    """The crypto library is not installed."""


def _fernet() -> Any:
    key = provider_secret_key()
    if not key:
        raise SecretBackendError(
            "BINAH_PROVIDER_SECRET_KEY is not set; provider API keys cannot be stored or read."
        )
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:  # pragma: no cover - deployment fault
        raise SecretBackendUnavailable(
            "the 'cryptography' package is required to store provider API keys"
        ) from exc
    try:
        return Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise SecretBackendError(
            "BINAH_PROVIDER_SECRET_KEY is not a valid Fernet key (32 url-safe base64 bytes)."
        ) from exc


def encrypt_secret(value: Any) -> str:
    """The token to store, or ``""`` for an empty value."""

    text = str(value or "").strip()
    if not text:
        return ""
    return _fernet().encrypt(text.encode("utf-8")).decode("utf-8")


def decrypt_secret(value: Any) -> str:
    """The key that was stored, or ``""`` for an empty token."""

    token = str(value or "").strip()
    if not token:
        return ""
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise SecretBackendError(
            "the stored provider API key could not be decrypted; re-enter it"
        ) from exc


def is_configured() -> bool:
    """Whether a secret key is present. Does not validate it."""

    return bool(provider_secret_key())


__all__ = [
    "SecretBackendError",
    "SecretBackendUnavailable",
    "decrypt_secret",
    "encrypt_secret",
    "is_configured",
]
