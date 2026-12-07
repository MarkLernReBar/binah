"""The one place a source credential is sealed, fingerprinted, or opened.

Sealing and opening delegate to :mod:`binah_providers.crypto`, the build's single
encrypted-at-rest helper. Nothing here reads an environment variable, invents a
second cipher, or keeps a plaintext fallback: a deployment with no
``BINAH_PROVIDER_SECRET_KEY`` refuses to store a token rather than writing one in
clear, and a token that cannot be decrypted raises instead of answering ``""``
(which would read as "this source has no credential" and silently stop pulling).

The fingerprint is the sha256 of the CIPHERTEXT, not of the plaintext: it tells a
run "the credential was replaced" without decrypting anything and without
holding a value in memory that any error could echo.
"""

from __future__ import annotations

import hashlib

from binah_providers.crypto import SecretBackendError, decrypt_secret, encrypt_secret

from .errors import SourceCredentialError


def seal(raw: object) -> tuple[str, str]:
    """Return ``(ciphertext, fingerprint)`` for a credential; both ``""`` for none."""

    text = str(raw or "").strip()
    if not text:
        return "", ""
    try:
        ciphertext = encrypt_secret(text)
    except SecretBackendError as exc:
        raise SourceCredentialError(
            "provider credentials cannot be stored until this deployment configures "
            "its secret key"
        ) from exc
    return ciphertext, fingerprint(ciphertext)


def fingerprint(ciphertext: object) -> str:
    """The sha256 of a stored ciphertext; ``""`` when there is none."""

    token = str(ciphertext or "")
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def read(ciphertext: object) -> str:
    """The plaintext credential, or ``""`` when the source holds none.

    Raises :class:`SourceCredentialError` when a stored token cannot be read. The
    message names the action a person must take and nothing about the value.
    """

    token = str(ciphertext or "").strip()
    if not token:
        return ""
    try:
        return decrypt_secret(token)
    except SecretBackendError as exc:
        raise SourceCredentialError(
            "the stored credential for this source cannot be read; enter it again"
        ) from exc


__all__ = ["fingerprint", "read", "seal"]
