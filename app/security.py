"""Cryptographic helpers: per-tenant HKDF DEKs, peppered token hashing.

Encryption scheme (PR-E, per-tenant keys):

* Master keys live in the versioned keyring (``app.config``); master
  versions are 1..99.
* Every NEW encryption uses a per-tenant data-encryption key (DEK)
  derived from the active master key with HKDF-SHA256::

      DEK = HKDF-SHA256(master_key,
                        salt=tenant_id.encode("utf-8"),
                        info=b"memorybridge:tenant-dek:v1",
                        length=32)

  Two tenants therefore never share an encryption key, and no DEK
  equals its master key.
* The stored ``key_version`` records which key encrypted a row:
  ``HKDF_OFFSET + master_version`` (master v1 -> 101) for HKDF DEKs,
  or the bare master version (< 100) for legacy rows written before
  per-tenant DEKs existed. Decryption dispatches on that stored
  version, so every legacy ciphertext stays readable for as long as
  its master version remains in ``ENCRYPTION_KEYS``.
* The AAD is unchanged (``mb:v1:{tenant_id}:{user_id}``): a ciphertext
  is still bound to its tenant AND user, now by two independent
  mechanisms (DEK + AAD).
* Receipts hash PLAINTEXT summaries (``app/receipts.py``), so this
  scheme change — and re-encryption via
  ``scripts/rotate_encryption_keys.py`` — cannot affect receipt
  verification.

Derived DEKs are cached in a bounded LRU keyed by (master key bytes,
tenant_id): derivation is cheap, but the hot store/recall paths would
otherwise repeat it per request. Keying by the master key BYTES (not
just the version number) means a reconfigured keyring can never be
served a stale DEK; eviction is harmless (the DEK is re-derived).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from functools import lru_cache
from typing import Optional, Tuple

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.config import HKDF_OFFSET, get_settings

__all__ = [
    "HKDF_OFFSET",
    "active_key_version",
    "decrypt_text",
    "derive_tenant_dek",
    "encrypt_text",
    "encrypt_text_with_version",
    "hash_token",
    "hash_token_candidates",
    "hkdf_key_version",
]

_HKDF_INFO = b"memorybridge:tenant-dek:v1"
_DEK_LENGTH = 32


def hash_token(token: str) -> str:
    """Hash for NEW token writes: always the current pepper."""
    if not token:
        raise ValueError("Token must not be empty")
    pepper = get_settings().token_hash_pepper
    return hmac.new(pepper, token.encode("utf-8"), hashlib.sha256).hexdigest()


def hash_token_candidates(token: str) -> list[str]:
    """Every hash a presented token may be stored under, current first.

    Dual lookup for the pepper transition: rows written before
    TOKEN_HASH_PEPPER was set carry the legacy-pepper hash. Lookups
    match any candidate; a legacy match is rehashed to the current
    pepper by the caller.
    """
    if not token:
        raise ValueError("Token must not be empty")
    from app.config import token_hash_peppers

    return [
        hmac.new(pepper, token.encode("utf-8"), hashlib.sha256).hexdigest()
        for pepper in token_hash_peppers()
    ]


def _aad(tenant_id: str, user_id: str) -> bytes:
    if not tenant_id or not user_id:
        raise ValueError("tenant_id and user_id are required for encryption AAD")
    return f"mb:v1:{tenant_id}:{user_id}".encode("utf-8")


def hkdf_key_version(master_version: int) -> int:
    """Stored key_version for HKDF DEKs derived from a master version."""
    return HKDF_OFFSET + master_version


def active_key_version() -> int:
    """Stored key_version new encryptions use (active master + offset)."""
    return hkdf_key_version(get_settings().keyring.active_version)


@lru_cache(maxsize=1024)
def _derive_dek(master_key: bytes, tenant_id: str) -> bytes:
    """HKDF-SHA256 DEK for one tenant under one master key (cached)."""
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=_DEK_LENGTH,
        salt=tenant_id.encode("utf-8"),
        info=_HKDF_INFO,
    )
    return hkdf.derive(master_key)


def derive_tenant_dek(master_version: int, tenant_id: str) -> bytes:
    """Per-tenant DEK derived from the given master key version.

    Raises RuntimeError (via the keyring) when the master version is
    not configured, ValueError for an empty tenant_id.
    """
    if not tenant_id:
        raise ValueError("tenant_id is required for DEK derivation")
    master_key = get_settings().keyring.get(master_version)
    return _derive_dek(master_key, tenant_id)


def _key_for_version(key_version: int, tenant_id: str) -> bytes:
    """Encryption key for a STORED key_version.

    >= HKDF_OFFSET: per-tenant DEK derived from master
    ``key_version - HKDF_OFFSET``. < HKDF_OFFSET: legacy row — the
    master key itself, exactly as before per-tenant DEKs. Unknown
    master versions fail closed with RuntimeError from the keyring.
    """
    if key_version >= HKDF_OFFSET:
        master_version = key_version - HKDF_OFFSET
        if master_version < 1:
            raise RuntimeError(f"Unknown encryption key version: {key_version}")
        return derive_tenant_dek(master_version, tenant_id)
    if key_version < 1:
        raise RuntimeError(f"Unknown encryption key version: {key_version}")
    return get_settings().keyring.get(key_version)


def encrypt_text_with_version(
    plain_text: str,
    *,
    tenant_id: str,
    user_id: str,
    key_version: int,
) -> Tuple[str, int]:
    """Encrypt under an explicit stored key_version.

    Used by the rotation CLI to re-encrypt rows to a chosen target
    version; ``encrypt_text`` is this with the active HKDF version.
    Returns (ciphertext_b64, key_version) with a fresh 12-byte nonce.
    """
    key = _key_for_version(key_version, tenant_id)
    aesgcm = AESGCM(key)
    nonce = os.urandom(12)
    ciphertext = aesgcm.encrypt(nonce, plain_text.encode("utf-8"), _aad(tenant_id, user_id))
    packed = base64.b64encode(nonce + ciphertext).decode("ascii")
    return packed, key_version


def encrypt_text(plain_text: str, *, tenant_id: str, user_id: str) -> Tuple[str, int]:
    """Encrypt with the active master version's per-tenant DEK.

    Returns (ciphertext_b64, key_version) where key_version is
    ``HKDF_OFFSET + active master version`` (e.g. 101 for master v1).
    """
    return encrypt_text_with_version(
        plain_text,
        tenant_id=tenant_id,
        user_id=user_id,
        key_version=active_key_version(),
    )


def decrypt_text(
    encrypted_b64: str,
    *,
    tenant_id: str,
    user_id: str,
    key_version: Optional[int] = None,
) -> str:
    """Decrypt a stored ciphertext.

    ``key_version`` is the row's stored version: >= 100 selects the
    per-tenant DEK of master ``key_version - 100``; < 100 is the
    legacy master-key path. When omitted, the active HKDF version is
    assumed (matching ``encrypt_text``).
    """
    version = key_version if key_version is not None else active_key_version()
    key = _key_for_version(version, tenant_id)
    aesgcm = AESGCM(key)
    data = base64.b64decode(encrypted_b64, validate=True)

    if len(data) < 13:
        raise ValueError("Encrypted payload is invalid")

    nonce = data[:12]
    ciphertext = data[12:]
    decrypted = aesgcm.decrypt(nonce, ciphertext, _aad(tenant_id, user_id))
    return decrypted.decode("utf-8")
