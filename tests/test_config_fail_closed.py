"""G10 (Phase B Wave 1): boot/config fail-closed paths.

``app/config.py`` is 81% covered and the missing lines are almost all
fail-closed validation (phase-A audit REPORT.md §3 G10): a refactor
that silently accepts a bad key, a short pepper or a short admin key
would boot a misconfigured server instead of failing loudly, and
nothing would catch it. Only the CORS "*" rejection was tested
(``tests/test_cors.py:27``); this file extends that pattern to the
keyring / pepper / admin-key / rate-limit parsers.

Hermeticity: every case runs in-process with ``monkeypatch`` env vars
plus ``clear_settings_cache()`` before/after (the autouse fixture
below), exactly the pattern ``test_cors.py`` already uses — no test
leaks a patched env or a cached ``Settings`` into the next test. The
three subprocess cases at the end additionally prove a bad env fails
the real boot (``import main`` calls ``get_settings()`` at module top)
with the same message.
"""

import base64
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import clear_settings_cache, get_settings

REPO_ROOT = Path(__file__).resolve().parent.parent

B64_32 = base64.b64encode(b"x" * 32).decode("ascii")
B64_32_B = base64.b64encode(b"y" * 32).decode("ascii")
B64_8 = base64.b64encode(b"z" * 8).decode("ascii")
LONG_SERVICE_KEY = "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz"


@pytest.fixture(autouse=True)
def _fresh_settings():
    clear_settings_cache()
    yield
    clear_settings_cache()


def _expect(monkeypatch, **env):
    """Apply env overrides, clear the cache, and return get_settings
    wrapped so the caller can assert the RuntimeError."""
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    clear_settings_cache()
    return pytest.raises(RuntimeError)


# --- EncryptionKeyring.get: unknown key version (config.py:26-27) --------


def test_keyring_get_unknown_version_raises():
    keyring = get_settings().keyring
    assert keyring.get(1) == base64.b64decode(B64_32)
    with pytest.raises(RuntimeError, match="Unknown encryption key version: 99"):
        keyring.get(99)


# --- ENCRYPTION_KEY: invalid base64 / wrong length (config.py:78-81) -----


def test_encryption_key_invalid_base64(monkeypatch):
    with _expect(monkeypatch, ENCRYPTION_KEY="!!!not-base64!!!", ENCRYPTION_KEYS=None) as exc:
        get_settings()
    assert "ENCRYPTION_KEY must be valid base64" in str(exc.value)


def test_encryption_key_wrong_length(monkeypatch):
    short = base64.b64encode(b"x" * 16).decode("ascii")
    with _expect(monkeypatch, ENCRYPTION_KEY=short, ENCRYPTION_KEYS=None) as exc:
        get_settings()
    assert "must decode to exactly 32 bytes" in str(exc.value)


def test_encryption_key_missing_entirely(monkeypatch):
    with _expect(monkeypatch, ENCRYPTION_KEY=None, ENCRYPTION_KEYS=None) as exc:
        get_settings()
    assert "ENCRYPTION_KEY is required" in str(exc.value)


# --- ENCRYPTION_KEYS multi-version parsing (config.py:99-110) -------------


def test_encryption_keys_entry_without_colon(monkeypatch):
    with _expect(monkeypatch, ENCRYPTION_KEYS="no-colon-here") as exc:
        get_settings()
    assert "ENCRYPTION_KEYS entries must be version:base64" in str(exc.value)


def test_encryption_keys_non_integer_version(monkeypatch):
    with _expect(monkeypatch, ENCRYPTION_KEYS=f"x:{B64_32}") as exc:
        get_settings()
    assert "ENCRYPTION_KEYS versions must be integers" in str(exc.value)


def test_encryption_keys_version_below_one(monkeypatch):
    with _expect(monkeypatch, ENCRYPTION_KEYS=f"0:{B64_32}") as exc:
        get_settings()
    assert "ENCRYPTION_KEYS versions must be >= 1" in str(exc.value)


def test_encryption_keys_duplicate_version(monkeypatch):
    with _expect(monkeypatch, ENCRYPTION_KEYS=f"1:{B64_32},1:{B64_32}") as exc:
        get_settings()
    assert "Duplicate ENCRYPTION_KEYS version: 1" in str(exc.value)


def test_encryption_keys_bad_base64_value(monkeypatch):
    with _expect(monkeypatch, ENCRYPTION_KEYS="1:!!!") as exc:
        get_settings()
    assert "ENCRYPTION_KEYS[1] must be valid base64" in str(exc.value)


def test_encryption_keys_all_empty_means_no_key(monkeypatch):
    with _expect(monkeypatch, ENCRYPTION_KEYS=",,,") as exc:
        get_settings()
    assert "At least one encryption key is required" in str(exc.value)


def test_encryption_keys_multi_version_happy_path(monkeypatch):
    """Positive control: two versions parse, active defaults to max,
    and an explicit ENCRYPTION_ACTIVE_VERSION selects the write key."""
    monkeypatch.setenv("ENCRYPTION_KEYS", f"1:{B64_32},2:{B64_32_B}")
    monkeypatch.delenv("ENCRYPTION_ACTIVE_VERSION", raising=False)
    clear_settings_cache()
    keyring = get_settings().keyring
    assert sorted(keyring.keys) == [1, 2]
    assert keyring.active_version == 2
    assert keyring.get(1) == b"x" * 32

    monkeypatch.setenv("ENCRYPTION_ACTIVE_VERSION", "1")
    clear_settings_cache()
    assert get_settings().keyring.active_version == 1


def test_encryption_active_version_must_be_integer(monkeypatch):
    with _expect(
        monkeypatch,
        ENCRYPTION_KEYS=f"1:{B64_32},2:{B64_32_B}",
        ENCRYPTION_ACTIVE_VERSION="x",
    ) as exc:
        get_settings()
    assert "ENCRYPTION_ACTIVE_VERSION must be an integer" in str(exc.value)


def test_encryption_active_version_must_exist_in_keyring(monkeypatch):
    with _expect(
        monkeypatch,
        ENCRYPTION_KEYS=f"1:{B64_32},2:{B64_32_B}",
        ENCRYPTION_ACTIVE_VERSION="7",
    ) as exc:
        get_settings()
    assert "ENCRYPTION_ACTIVE_VERSION must exist in the keyring" in str(exc.value)


# --- MEMORYBRIDGE_RECEIPT_SIGNING_KEY / KEYS (DESIGN.md §2.1, case 9) ------
# Mirror of the ENCRYPTION keyring parsers above, with the receipt var
# names and the >= 32-byte floor. A missing key is legal (keyring None)
# — fail-closed is enforced per-endpoint, not at boot.

RC_B64_32 = base64.b64encode(b"r" * 32).decode("ascii")
RC_B64_32_B = base64.b64encode(b"s" * 32).decode("ascii")
RC_B64_16 = base64.b64encode(b"r" * 16).decode("ascii")


def test_receipt_signing_key_invalid_base64(monkeypatch):
    with _expect(
        monkeypatch,
        MEMORYBRIDGE_RECEIPT_SIGNING_KEY="!!!not-base64!!!",
        MEMORYBRIDGE_RECEIPT_SIGNING_KEYS=None,
    ) as exc:
        get_settings()
    assert "MEMORYBRIDGE_RECEIPT_SIGNING_KEY must be valid base64" in str(exc.value)


def test_receipt_signing_key_too_short(monkeypatch):
    with _expect(
        monkeypatch,
        MEMORYBRIDGE_RECEIPT_SIGNING_KEY=RC_B64_16,
        MEMORYBRIDGE_RECEIPT_SIGNING_KEYS=None,
    ) as exc:
        get_settings()
    assert "MEMORYBRIDGE_RECEIPT_SIGNING_KEY must decode to at least 32 bytes" in str(
        exc.value
    )


def test_receipt_signing_keys_entry_without_colon(monkeypatch):
    with _expect(
        monkeypatch, MEMORYBRIDGE_RECEIPT_SIGNING_KEYS="no-colon-here"
    ) as exc:
        get_settings()
    assert (
        "MEMORYBRIDGE_RECEIPT_SIGNING_KEYS entries must be version:base64"
        in str(exc.value)
    )


def test_receipt_signing_keys_non_integer_version(monkeypatch):
    with _expect(
        monkeypatch, MEMORYBRIDGE_RECEIPT_SIGNING_KEYS=f"x:{RC_B64_32}"
    ) as exc:
        get_settings()
    assert "MEMORYBRIDGE_RECEIPT_SIGNING_KEYS versions must be integers" in str(
        exc.value
    )


def test_receipt_signing_keys_version_below_one(monkeypatch):
    with _expect(
        monkeypatch, MEMORYBRIDGE_RECEIPT_SIGNING_KEYS=f"0:{RC_B64_32}"
    ) as exc:
        get_settings()
    assert "MEMORYBRIDGE_RECEIPT_SIGNING_KEYS versions must be >= 1" in str(exc.value)


def test_receipt_signing_keys_duplicate_version(monkeypatch):
    with _expect(
        monkeypatch,
        MEMORYBRIDGE_RECEIPT_SIGNING_KEYS=f"1:{RC_B64_32},1:{RC_B64_32}",
    ) as exc:
        get_settings()
    assert "Duplicate MEMORYBRIDGE_RECEIPT_SIGNING_KEYS version: 1" in str(exc.value)


def test_receipt_signing_keys_bad_base64_value(monkeypatch):
    with _expect(
        monkeypatch, MEMORYBRIDGE_RECEIPT_SIGNING_KEYS="1:!!!"
    ) as exc:
        get_settings()
    assert "MEMORYBRIDGE_RECEIPT_SIGNING_KEYS[1] must be valid base64" in str(
        exc.value
    )


def test_receipt_signing_keys_multi_version_happy_path(monkeypatch):
    """Positive control: two versions parse, active defaults to max,
    and an explicit MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION
    selects the signing key."""
    monkeypatch.setenv(
        "MEMORYBRIDGE_RECEIPT_SIGNING_KEYS", f"1:{RC_B64_32},2:{RC_B64_32_B}"
    )
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", raising=False)
    clear_settings_cache()
    keyring = get_settings().receipt_signing_keyring
    assert sorted(keyring.keys) == [1, 2]
    assert keyring.active_version == 2
    assert keyring.get(1) == b"r" * 32

    monkeypatch.setenv("MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", "1")
    clear_settings_cache()
    assert get_settings().receipt_signing_keyring.active_version == 1


def test_receipt_signing_active_version_must_exist_in_keyring(monkeypatch):
    with _expect(
        monkeypatch,
        MEMORYBRIDGE_RECEIPT_SIGNING_KEYS=f"1:{RC_B64_32},2:{RC_B64_32_B}",
        MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION="7",
    ) as exc:
        get_settings()
    assert (
        "MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION must exist in the keyring"
        in str(exc.value)
    )


def test_receipt_signing_keyring_get_unknown_version_raises(monkeypatch):
    monkeypatch.setenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEYS", f"1:{RC_B64_32}")
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", raising=False)
    clear_settings_cache()
    keyring = get_settings().receipt_signing_keyring
    assert keyring.get(1) == b"r" * 32
    with pytest.raises(
        RuntimeError, match="Unknown receipt signing key version: 99"
    ):
        keyring.get(99)


def test_receipt_signing_single_key_happy_path(monkeypatch):
    """Positive control: a lone MEMORYBRIDGE_RECEIPT_SIGNING_KEY
    becomes version 1 (KEYS unset)."""
    monkeypatch.setenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEY", RC_B64_32)
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEYS", raising=False)
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", raising=False)
    clear_settings_cache()
    keyring = get_settings().receipt_signing_keyring
    assert sorted(keyring.keys) == [1]
    assert keyring.active_version == 1
    assert keyring.get(1) == b"r" * 32


def test_receipt_signing_key_missing_is_none(monkeypatch):
    """Positive control: neither var set is legal — the keyring is
    None and the endpoints fail closed per-endpoint (§2.2)."""
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEY", raising=False)
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEYS", raising=False)
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", raising=False)
    clear_settings_cache()
    assert get_settings().receipt_signing_keyring is None


# --- SERVICE_API_KEYS / ADMIN_API_KEY (config.py:157-169) -----------------


def test_service_api_keys_missing(monkeypatch):
    with _expect(monkeypatch, SERVICE_API_KEYS=None) as exc:
        get_settings()
    assert "SERVICE_API_KEYS is required for bootstrap authentication" in str(exc.value)


def test_service_api_keys_short_entry(monkeypatch):
    with _expect(monkeypatch, SERVICE_API_KEYS="too-short") as exc:
        get_settings()
    assert "SERVICE_API_KEYS entries must be at least 24 characters" in str(exc.value)


def test_service_api_keys_short_entry_among_valid(monkeypatch):
    with _expect(
        monkeypatch, SERVICE_API_KEYS=f"{LONG_SERVICE_KEY},short"
    ) as exc:
        get_settings()
    assert "SERVICE_API_KEYS entries must be at least 24 characters" in str(exc.value)


def test_admin_api_key_short(monkeypatch):
    with _expect(monkeypatch, ADMIN_API_KEY="too-short-admin-key") as exc:
        get_settings()
    assert "ADMIN_API_KEY must be at least 32 characters" in str(exc.value)


def test_admin_api_key_absent_is_optional(monkeypatch):
    """Positive control: no ADMIN_API_KEY is legal (admin API off)."""
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    clear_settings_cache()
    assert get_settings().admin_api_key_hash is None


# --- TOKEN_HASH_PEPPER (config.py:183-186) --------------------------------


def test_pepper_invalid_base64(monkeypatch):
    with _expect(monkeypatch, TOKEN_HASH_PEPPER="!!!") as exc:
        get_settings()
    assert "TOKEN_HASH_PEPPER must be valid base64" in str(exc.value)


def test_pepper_too_short(monkeypatch):
    with _expect(monkeypatch, TOKEN_HASH_PEPPER=B64_8) as exc:
        get_settings()
    assert "TOKEN_HASH_PEPPER must decode to at least 16 bytes" in str(exc.value)


# --- Rate limits (config.py:199-200, 213-214, 225-226) --------------------


def test_rate_limit_non_integer(monkeypatch):
    with _expect(monkeypatch, RATE_LIMIT_REQUESTS="abc") as exc:
        get_settings()
    assert "Rate limit settings must be integers" in str(exc.value)


def test_rate_limit_non_positive(monkeypatch):
    with _expect(monkeypatch, RATE_LIMIT_REQUESTS="0") as exc:
        get_settings()
    assert "Rate limit settings must be positive" in str(exc.value)


def test_rate_limit_window_non_positive(monkeypatch):
    with _expect(monkeypatch, RATE_LIMIT_WINDOW_SECONDS="-5") as exc:
        get_settings()
    assert "Rate limit settings must be positive" in str(exc.value)


def test_auth_fail_rate_limit_non_integer(monkeypatch):
    with _expect(monkeypatch, MEMORYBRIDGE_AUTH_FAIL_LIMIT="many") as exc:
        get_settings()
    assert "Auth failure rate limit settings must be integers" in str(exc.value)


def test_auth_fail_rate_limit_non_positive(monkeypatch):
    with _expect(monkeypatch, MEMORYBRIDGE_AUTH_FAIL_WINDOW_SECONDS="0") as exc:
        get_settings()
    assert "Auth failure rate limit settings must be positive" in str(exc.value)


# --- MAX_REQUEST_BYTES (config.py:225-226) ---------------------------------


def test_max_request_bytes_non_integer(monkeypatch):
    with _expect(monkeypatch, MAX_REQUEST_BYTES="huge") as exc:
        get_settings()
    assert "MAX_REQUEST_BYTES must be an integer" in str(exc.value)


def test_max_request_bytes_below_floor(monkeypatch):
    with _expect(monkeypatch, MAX_REQUEST_BYTES="512") as exc:
        get_settings()
    assert "MAX_REQUEST_BYTES must be at least 1024" in str(exc.value)


# --- CORS_ORIGINS set-but-empty (config.py:251) ----------------------------


def test_cors_origins_set_but_empty(monkeypatch):
    with _expect(monkeypatch, CORS_ORIGINS=" , ,") as exc:
        get_settings()
    assert "CORS_ORIGINS is set but contains no valid origins" in str(exc.value)


# --- DATABASE_URL (config.py:60-63 via _require) ---------------------------


def test_database_url_missing(monkeypatch):
    with _expect(monkeypatch, DATABASE_URL=None) as exc:
        get_settings()
    assert "DATABASE_URL is required" in str(exc.value)


def test_database_url_postgres_scheme_rewritten(monkeypatch):
    """Positive control for config.py:71 — the legacy ``postgres://``
    scheme is rewritten to ``postgresql://`` at parse time."""
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@host/db")
    clear_settings_cache()
    assert get_settings().database_url == "postgresql://user:pass@host/db"


def test_pepper_falls_back_to_keyring_material(monkeypatch):
    """Positive control for config.py:190-192 — with no
    TOKEN_HASH_PEPPER the pepper is deterministically derived from the
    active encryption key, so hashes stay stable in development."""
    import hashlib

    monkeypatch.delenv("TOKEN_HASH_PEPPER", raising=False)
    clear_settings_cache()
    settings = get_settings()
    expected = hashlib.sha256(b"memorybridge-dev-pepper:" + base64.b64decode(B64_32)).digest()
    assert settings.token_hash_pepper == expected


# --- Subprocess boot: the same failures must kill `import main` ------------


def _boot_env(**overrides):
    """A bootable env for a subprocess: conftest's valid values plus one
    bad var. ``PYTHONPATH`` points at the repo root so ``import main``
    resolves there, not wherever pytest was launched from."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.setdefault("DATABASE_URL", "sqlite://")
    env.setdefault("ENCRYPTION_KEY", B64_32)
    env.setdefault("SERVICE_API_KEYS", LONG_SERVICE_KEY)
    env.setdefault("TOKEN_HASH_PEPPER", base64.b64encode(b"p" * 32).decode("ascii"))
    for name, value in overrides.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


@pytest.mark.parametrize(
    "overrides, fragment",
    [
        ({"ENCRYPTION_KEY": "!!!not-base64!!!", "ENCRYPTION_KEYS": None},
         "ENCRYPTION_KEY must be valid base64"),
        ({"ADMIN_API_KEY": "too-short"}, "ADMIN_API_KEY must be at least 32 characters"),
        ({"TOKEN_HASH_PEPPER": B64_8}, "TOKEN_HASH_PEPPER must decode to at least 16 bytes"),
        ({"RATE_LIMIT_REQUESTS": "abc"}, "Rate limit settings must be integers"),
        ({"CORS_ORIGINS": " , ,"}, "CORS_ORIGINS is set but contains no valid origins"),
        ({"MEMORYBRIDGE_RECEIPT_SIGNING_KEY": "!!!not-base64!!!",
          "MEMORYBRIDGE_RECEIPT_SIGNING_KEYS": None},
         "MEMORYBRIDGE_RECEIPT_SIGNING_KEY must be valid base64"),
    ],
)
def test_bad_env_fails_app_import(overrides, fragment):
    """Fail closed at boot: ``main.py`` calls ``get_settings()`` at
    import, so a bad env must make the process exit non-zero with the
    validation message — not boot a misconfigured server."""
    env = _boot_env(**overrides)
    if overrides.get("ENCRYPTION_KEYS") is None and "ENCRYPTION_KEYS" in env:
        env.pop("ENCRYPTION_KEYS", None)
    proc = subprocess.run(
        [sys.executable, "-c", "import main"],
        env=env,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode != 0, proc.stdout
    assert "RuntimeError" in proc.stderr
    assert fragment in proc.stderr
