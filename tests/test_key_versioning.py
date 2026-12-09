import base64
import os

import pytest


@pytest.fixture()
def versioned_keyring_env(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setenv(
        "ENCRYPTION_KEYS",
        "1:"
        + base64.b64encode(b"1" * 32).decode("ascii")
        + ",2:"
        + base64.b64encode(b"2" * 32).decode("ascii"),
    )
    monkeypatch.setenv("ENCRYPTION_ACTIVE_VERSION", "2")
    monkeypatch.delenv("ENCRYPTION_KEY", raising=False)
    monkeypatch.setenv("SERVICE_API_KEYS", "mbs_keyring_test_key_abcdefghijkl")
    monkeypatch.setenv("TOKEN_HASH_PEPPER", base64.b64encode(b"k" * 32).decode("ascii"))

    from app.config import clear_settings_cache

    clear_settings_cache()
    yield
    clear_settings_cache()


def _legacy_encrypt(master_key: bytes, plaintext: bytes, aad: bytes) -> str:
    """Pre-PR-E encryption: master key used directly (stored version < 100)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    import os as pyos

    nonce = pyos.urandom(12)
    ct = AESGCM(master_key).encrypt(nonce, plaintext, aad)
    return base64.b64encode(nonce + ct).decode("ascii")


def test_active_version_used_for_new_writes_and_old_version_still_decrypts(versioned_keyring_env):
    from app.config import get_settings
    from app.security import decrypt_text, encrypt_text

    settings = get_settings()
    assert settings.keyring.active_version == 2

    # PR-E: new writes use the per-tenant HKDF DEK of the active
    # master version, stored as 100 + master version (102 here).
    packed, version = encrypt_text("v2 memory", tenant_id="t", user_id="u")
    assert version == 102
    assert decrypt_text(packed, tenant_id="t", user_id="u", key_version=102) == "v2 memory"

    # Legacy rows (master key used directly, stored version < 100)
    # stay readable for every configured master version.
    legacy_v1 = _legacy_encrypt(settings.keyring.get(1), b"legacy memory", b"mb:v1:t:u")
    assert decrypt_text(legacy_v1, tenant_id="t", user_id="u", key_version=1) == "legacy memory"

    legacy_v2 = _legacy_encrypt(settings.keyring.get(2), b"legacy v2 memory", b"mb:v1:t:u")
    assert decrypt_text(legacy_v2, tenant_id="t", user_id="u", key_version=2) == "legacy v2 memory"
