"""Centralized runtime configuration with fail-closed validation."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, FrozenSet, Tuple, Union
from urllib.parse import urlparse

# A parsed TRUSTED_PROXY_CIDRS entry (IPv4 or IPv6 network).
IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]


# Stored key_versions >= HKDF_OFFSET are per-tenant HKDF DEKs derived
# from master version (stored - HKDF_OFFSET); stored versions below
# the offset are legacy rows encrypted with the master key directly
# (see app/security.py). Master versions must therefore stay below
# the offset, or a legacy stored version would be ambiguous.
HKDF_OFFSET = 100


@dataclass(frozen=True)
class EncryptionKeyring:
    """Versioned AES-256 MASTER keys (versions 1..99).

    New writes use a per-tenant DEK derived from active_version and
    store ``HKDF_OFFSET + active_version`` as the row's key_version;
    reads dispatch on the stored version (HKDF DEK or legacy master
    key). See app/security.py.
    """

    keys: Dict[int, bytes]
    active_version: int

    def get(self, version: int) -> bytes:
        try:
            return self.keys[version]
        except KeyError as exc:
            raise RuntimeError(f"Unknown encryption key version: {version}") from exc


@dataclass(frozen=True)
class ReceiptSigningKeyring:
    """Versioned HMAC-SHA256 receipt signing keys. Mirrors EncryptionKeyring.

    Signing always uses active_version; verification uses the key matching
    the receipt's stored key id (``receipt-v{n}`` -> version ``n``).
    """

    keys: Dict[int, bytes]
    active_version: int

    def get(self, version: int) -> bytes:
        try:
            return self.keys[version]
        except KeyError as exc:
            raise RuntimeError(f"Unknown receipt signing key version: {version}") from exc


@dataclass(frozen=True)
class RateLimitSettings:
    requests: int
    window_seconds: int


@dataclass(frozen=True)
class Settings:
    database_url: str
    keyring: EncryptionKeyring
    # Provable-memory receipt signing (DESIGN.md §2). None when neither
    # MEMORYBRIDGE_RECEIPT_SIGNING_KEY nor ..._KEYS is set: receipts are
    # then disabled and store/update-with-summary/verify fail closed
    # per endpoint instead of failing boot.
    receipt_signing_keyring: ReceiptSigningKeyring | None
    env_service_key_hashes: FrozenSet[str]
    admin_api_key_hash: str | None
    # RapidAPI marketplace channel: the proxy secret Rapid's runtime
    # sends as X-RapidAPI-Proxy-Secret. None = channel disabled (any
    # request presenting the header is rejected). The raw value is
    # compared directly (it is a shared secret from the provider
    # dashboard, not a key we issue), so it is never hashed or logged.
    rapidapi_proxy_secret: str | None
    # Paid-checkout gate (external-auditor verdict, 10 Dec 2026):
    # new Stripe Checkout sessions are created only when
    # PAID_CHECKOUT_ENABLED=true. Default closed until the webhook
    # recovery sweeper is live and the refund/dispute webhook events
    # are subscribed; existing subscribers keep in-place plan changes.
    paid_checkout_enabled: bool
    token_hash_pepper: bytes
    # The pepper hashes were written with before TOKEN_HASH_PEPPER was
    # set (the deterministic dev fallback). Lookups accept it as a
    # second candidate so setting the env pepper never breaks stored
    # user/session tokens, API keys, or recovery codes.
    token_hash_pepper_legacy: bytes
    rate_limit: RateLimitSettings
    # S3: failed-auth bucket (checked before any key hashing/lookup).
    # Env-overridable so tests can use a small limit without sleeping.
    auth_fail_rate_limit: RateLimitSettings
    default_tenant_slug: str
    max_request_bytes: int
    metrics_enabled: bool
    stripe_secret_key: str | None
    stripe_webhook_secret: str | None
    stripe_price_starter: str | None
    stripe_price_growth: str | None
    public_base_url: str
    billing_success_url: str | None
    billing_cancel_url: str | None
    redis_url: str | None
    cors_origins: Tuple[str, ...]
    # Auth hardening: direct peers inside these networks may speak for
    # the real client via X-Forwarded-For / X-Real-IP (see
    # app.auth_rate_limit.client_ip). Parsed networks, never raw
    # strings, so a malformed entry fails boot instead of silently
    # trusting (or distrusting) the wrong hops at request time.
    trusted_proxy_cidrs: Tuple[IPNetwork, ...]


def _require(name: str) -> str:
    value = os.getenv(name)
    if not value or not value.strip():
        raise RuntimeError(f"{name} is required")
    return value.strip()


def _parse_database_url() -> str:
    database_url = _require("DATABASE_URL")
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)
    return database_url


def _decode_aes_key(raw: str, source: str) -> bytes:
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RuntimeError(f"{source} must be valid base64") from exc
    if len(key) != 32:
        raise RuntimeError(f"{source} must decode to exactly 32 bytes")
    return key


def _parse_keyring() -> EncryptionKeyring:
    """
    Accept either:
      ENCRYPTION_KEY=<base64>                 → version 1
      ENCRYPTION_KEYS=1:<b64>,2:<b64>         → multi-version
      ENCRYPTION_ACTIVE_VERSION=2             → write version (default: max)
    """
    multi = os.getenv("ENCRYPTION_KEYS", "").strip()
    keys: Dict[int, bytes] = {}

    if multi:
        for part in multi.split(","):
            part = part.strip()
            if not part:
                continue
            if ":" not in part:
                raise RuntimeError("ENCRYPTION_KEYS entries must be version:base64")
            version_raw, key_raw = part.split(":", 1)
            try:
                version = int(version_raw)
            except ValueError as exc:
                raise RuntimeError("ENCRYPTION_KEYS versions must be integers") from exc
            if version < 1:
                raise RuntimeError("ENCRYPTION_KEYS versions must be >= 1")
            if version >= HKDF_OFFSET:
                raise RuntimeError(
                    "ENCRYPTION_KEYS versions must be < 100 "
                    "(100+ is reserved for HKDF-derived per-tenant key versions)"
                )
            if version in keys:
                raise RuntimeError(f"Duplicate ENCRYPTION_KEYS version: {version}")
            keys[version] = _decode_aes_key(key_raw.strip(), f"ENCRYPTION_KEYS[{version}]")
    else:
        keys[1] = _decode_aes_key(_require("ENCRYPTION_KEY"), "ENCRYPTION_KEY")

    if not keys:
        raise RuntimeError("At least one encryption key is required")

    active_raw = os.getenv("ENCRYPTION_ACTIVE_VERSION", "").strip()
    if active_raw:
        try:
            active_version = int(active_raw)
        except ValueError as exc:
            raise RuntimeError("ENCRYPTION_ACTIVE_VERSION must be an integer") from exc
        if active_version not in keys:
            raise RuntimeError("ENCRYPTION_ACTIVE_VERSION must exist in the keyring")
    else:
        active_version = max(keys)

    return EncryptionKeyring(keys=keys, active_version=active_version)


def _decode_receipt_key(raw: str, source: str) -> bytes:
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RuntimeError(f"{source} must be valid base64") from exc
    if len(key) < 32:
        raise RuntimeError(f"{source} must decode to at least 32 bytes")
    return key


def _parse_receipt_signing_keyring() -> ReceiptSigningKeyring | None:
    """
    Accept either:
      MEMORYBRIDGE_RECEIPT_SIGNING_KEY=<base64>          → version 1
      MEMORYBRIDGE_RECEIPT_SIGNING_KEYS=1:<b64>,2:<b64>  → multi-version
      MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION=2      → signing version (default: max)

    Returns None when neither var is set (receipts disabled; endpoints
    fail closed per §2.2). A present-but-malformed value fails boot with
    RuntimeError, mirroring _parse_keyring. When _KEYS is set and
    non-empty it wins and the single-key var is ignored.
    """
    multi = os.getenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEYS", "").strip()
    keys: Dict[int, bytes] = {}

    if multi:
        for part in multi.split(","):
            part = part.strip()
            if not part:
                continue
            if ":" not in part:
                raise RuntimeError(
                    "MEMORYBRIDGE_RECEIPT_SIGNING_KEYS entries must be version:base64"
                )
            version_raw, key_raw = part.split(":", 1)
            try:
                version = int(version_raw)
            except ValueError as exc:
                raise RuntimeError(
                    "MEMORYBRIDGE_RECEIPT_SIGNING_KEYS versions must be integers"
                ) from exc
            if version < 1:
                raise RuntimeError(
                    "MEMORYBRIDGE_RECEIPT_SIGNING_KEYS versions must be >= 1"
                )
            if version in keys:
                raise RuntimeError(
                    f"Duplicate MEMORYBRIDGE_RECEIPT_SIGNING_KEYS version: {version}"
                )
            keys[version] = _decode_receipt_key(
                key_raw.strip(), f"MEMORYBRIDGE_RECEIPT_SIGNING_KEYS[{version}]"
            )
    else:
        single = os.getenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEY", "").strip()
        if single:
            keys[1] = _decode_receipt_key(
                single, "MEMORYBRIDGE_RECEIPT_SIGNING_KEY"
            )
        else:
            return None

    if not keys:
        return None

    active_raw = os.getenv("MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", "").strip()
    if active_raw:
        try:
            active_version = int(active_raw)
        except ValueError as exc:
            raise RuntimeError(
                "MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION must be an integer"
            ) from exc
        if active_version not in keys:
            raise RuntimeError(
                "MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION must exist in the keyring"
            )
    else:
        active_version = max(keys)

    return ReceiptSigningKeyring(keys=keys, active_version=active_version)


# Versioned hashes for service/admin API keys.
# v1 = legacy plain SHA-256 (no pepper). Stored v1 hashes keep verifying
# so existing keys do not break; new keys are issued as v2.
# v2 = HMAC-SHA256 with the token pepper (same pepper as user/session
# tokens). Setting or rotating TOKEN_HASH_PEPPER does NOT break stored
# hashes: lookups try the current pepper first, then the legacy
# (pre-pepper fallback) pepper, and a legacy match is opportunistically
# rehashed to the current pepper (dual lookup, external-auditor fix,
# 10 Dec 2026).
API_KEY_HASH_VERSION_V1 = 1
API_KEY_HASH_VERSION_V2 = 2
CURRENT_API_KEY_HASH_VERSION = API_KEY_HASH_VERSION_V2


def _hash_api_key(key: str) -> str:
    """Legacy v1 hash: plain SHA-256. Kept for verifying stored v1 keys."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _hash_api_key_v2(key: str, pepper: bytes) -> str:
    """v2 hash: HMAC-SHA256 with the token pepper."""
    return hmac.new(pepper, key.encode("utf-8"), hashlib.sha256).hexdigest()


def _parse_env_service_keys(pepper: bytes) -> FrozenSet[str]:
    raw = os.getenv("SERVICE_API_KEYS", "").strip()
    keys = [item.strip() for item in raw.split(",") if item.strip()]
    if not keys:
        raise RuntimeError("SERVICE_API_KEYS is required for bootstrap authentication")
    for key in keys:
        if len(key) < 24:
            raise RuntimeError("SERVICE_API_KEYS entries must be at least 24 characters")
    return frozenset(_hash_api_key_v2(key, pepper) for key in keys)


def _parse_admin_key(pepper: bytes) -> str | None:
    raw = os.getenv("ADMIN_API_KEY", "").strip()
    if not raw:
        return None
    if len(raw) < 32:
        raise RuntimeError("ADMIN_API_KEY must be at least 32 characters")
    return _hash_api_key_v2(raw, pepper)


def _parse_rapidapi_proxy_secret() -> str | None:
    raw = os.getenv("RAPIDAPI_PROXY_SECRET", "").strip()
    if not raw:
        return None
    if len(raw) < 16:
        raise RuntimeError("RAPIDAPI_PROXY_SECRET must be at least 16 characters")
    return raw


def _legacy_pepper() -> bytes:
    """The pepper in effect before TOKEN_HASH_PEPPER was ever set.

    Deterministic fallback derived from ENCRYPTION material. Stored
    hashes written while the env pepper was unset used this value;
    dual lookup keeps accepting it (and rehashes on use) so setting
    TOKEN_HASH_PEPPER later breaks nothing.
    """
    keyring = _parse_keyring()
    material = keyring.get(keyring.active_version)
    return hashlib.sha256(b"memorybridge-dev-pepper:" + material).digest()


def _parse_pepper() -> bytes:
    """
    Optional HMAC pepper for credential hashing.
    If unset, fall back to the legacy derivation so hashes remain
    stable — production should set TOKEN_HASH_PEPPER.
    """
    raw = os.getenv("TOKEN_HASH_PEPPER", "").strip()
    if raw:
        try:
            pepper = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise RuntimeError("TOKEN_HASH_PEPPER must be valid base64") from exc
        if len(pepper) < 16:
            raise RuntimeError("TOKEN_HASH_PEPPER must decode to at least 16 bytes")
        return pepper

    return _legacy_pepper()


def token_hash_peppers() -> list[bytes]:
    """Peppers to try for a stored-hash lookup, current first.

    Deduplicated: while TOKEN_HASH_PEPPER is unset the current pepper
    IS the legacy one, so the list has one entry and behavior is
    unchanged.
    """
    settings = get_settings()
    peppers = [settings.token_hash_pepper]
    if settings.token_hash_pepper_legacy != settings.token_hash_pepper:
        peppers.append(settings.token_hash_pepper_legacy)
    return peppers


def _parse_rate_limit() -> RateLimitSettings:
    try:
        requests = int(os.getenv("RATE_LIMIT_REQUESTS", "120"))
        window_seconds = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
    except ValueError as exc:
        raise RuntimeError("Rate limit settings must be integers") from exc
    if requests <= 0 or window_seconds <= 0:
        raise RuntimeError("Rate limit settings must be positive")
    return RateLimitSettings(requests=requests, window_seconds=window_seconds)


def _parse_auth_fail_rate_limit() -> RateLimitSettings:
    """S3 failed-auth bucket: ~20 failures/min per IP by default."""
    try:
        requests = int(os.getenv("MEMORYBRIDGE_AUTH_FAIL_LIMIT", "20"))
        window_seconds = int(
            os.getenv("MEMORYBRIDGE_AUTH_FAIL_WINDOW_SECONDS", "60")
        )
    except ValueError as exc:
        raise RuntimeError(
            "Auth failure rate limit settings must be integers"
        ) from exc
    if requests <= 0 or window_seconds <= 0:
        raise RuntimeError("Auth failure rate limit settings must be positive")
    return RateLimitSettings(requests=requests, window_seconds=window_seconds)


def _parse_max_request_bytes() -> int:
    try:
        value = int(os.getenv("MAX_REQUEST_BYTES", "262144"))
    except ValueError as exc:
        raise RuntimeError("MAX_REQUEST_BYTES must be an integer") from exc
    if value < 1024:
        raise RuntimeError("MAX_REQUEST_BYTES must be at least 1024")
    return value


def _parse_cors_origins(public_base_url: str) -> Tuple[str, ...]:
    """
    Explicit browser origins only. Never allow "*" — credentials-safe CORS
    requires a concrete allowlist (frontend production domain + local Vite).
    """
    raw = os.getenv("CORS_ORIGINS", "").strip()
    origins: list[str] = []
    if raw:
        for part in raw.split(","):
            origin = part.strip().rstrip("/")
            if not origin:
                continue
            if origin == "*":
                raise RuntimeError(
                    "CORS_ORIGINS cannot be '*'. Set explicit frontend origins "
                    "(e.g. https://your-frontend.example,http://localhost:5173)."
                )
            origins.append(origin)
        if not origins:
            raise RuntimeError("CORS_ORIGINS is set but contains no valid origins")
        # Preserve order, drop duplicates.
        return tuple(dict.fromkeys(origins))

    parsed = urlparse(public_base_url)
    defaults: list[str] = []
    if parsed.scheme and parsed.netloc:
        defaults.append(f"{parsed.scheme}://{parsed.netloc}")
    defaults.extend(
        [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:4173",
            "http://127.0.0.1:4173",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ]
    )
    return tuple(dict.fromkeys(defaults))


# Default trusted proxies when TRUSTED_PROXY_CIDRS is unset/blank:
# private + loopback ranges only. Railway's edge proxy reaches the
# app from a private address, so the default trusts it, while a
# public direct peer (the app exposed without a proxy, or a client
# bypassing the edge) is NOT trusted and cannot spoof its bucket IP
# with forged forwarding headers. Operators fronting the app with a
# public-IP proxy/CDN must list that proxy explicitly.
_DEFAULT_TRUSTED_PROXY_CIDRS: Tuple[str, ...] = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "127.0.0.0/8",
    "::1/128",
)

# Explicit opt-out spellings: trust NO proxy (forwarding headers are
# always ignored). Useful when the app is directly exposed.
_TRUSTED_PROXY_NONE = frozenset({"none", "off", "disabled"})


def _parse_trusted_proxy_cidrs() -> Tuple[IPNetwork, ...]:
    """Parse TRUSTED_PROXY_CIDRS (comma-separated CIDRs or bare IPs).

    Unset/blank -> the private+loopback default above. ``none`` (or
    ``off``/``disabled``) -> trust no proxy at all. A set value is
    used exactly as given (no merging with the default), and any
    malformed entry fails boot, mirroring the other parsers: a typo
    must not silently widen or narrow proxy trust in production.
    Bare IPs are accepted as host networks (/32 or /128); host bits
    in a CIDR (``10.0.0.1/8``) are masked to the network address.
    """
    raw = os.getenv("TRUSTED_PROXY_CIDRS", "").strip()
    if not raw:
        return tuple(
            ipaddress.ip_network(entry) for entry in _DEFAULT_TRUSTED_PROXY_CIDRS
        )
    if raw.lower() in _TRUSTED_PROXY_NONE:
        return ()
    networks: list[IPNetwork] = []
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError as exc:
            raise RuntimeError(
                "TRUSTED_PROXY_CIDRS entries must be valid CIDRs or IPs"
            ) from exc
    if not networks:
        raise RuntimeError("TRUSTED_PROXY_CIDRS is set but contains no valid CIDRs")
    # Preserve order, drop duplicates (same convention as CORS origins).
    return tuple(dict.fromkeys(networks))



@lru_cache(maxsize=1)
def get_settings() -> Settings:
    public_base_url = (
        os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").strip() or "http://localhost:8000"
    ).rstrip("/")
    # The token pepper is parsed before the env/admin key hashes because
    # v2 key hashes are HMACs keyed by that pepper.
    pepper = _parse_pepper()
    return Settings(
        database_url=_parse_database_url(),
        keyring=_parse_keyring(),
        receipt_signing_keyring=_parse_receipt_signing_keyring(),
        env_service_key_hashes=_parse_env_service_keys(pepper),
        admin_api_key_hash=_parse_admin_key(pepper),
        rapidapi_proxy_secret=_parse_rapidapi_proxy_secret(),
        paid_checkout_enabled=os.getenv("PAID_CHECKOUT_ENABLED", "").strip().lower()
        in {"1", "true", "yes"},
        token_hash_pepper=pepper,
        token_hash_pepper_legacy=_legacy_pepper(),
        rate_limit=_parse_rate_limit(),
        auth_fail_rate_limit=_parse_auth_fail_rate_limit(),
        default_tenant_slug=os.getenv("DEFAULT_TENANT_SLUG", "default").strip() or "default",
        max_request_bytes=_parse_max_request_bytes(),
        metrics_enabled=os.getenv("METRICS_ENABLED", "true").strip().lower()
        not in {"0", "false", "no"},
        stripe_secret_key=os.getenv("STRIPE_SECRET_KEY", "").strip() or None,
        stripe_webhook_secret=os.getenv("STRIPE_WEBHOOK_SECRET", "").strip() or None,
        stripe_price_starter=os.getenv("STRIPE_PRICE_STARTER", "").strip() or None,
        stripe_price_growth=os.getenv("STRIPE_PRICE_GROWTH", "").strip() or None,
        public_base_url=public_base_url,
        billing_success_url=os.getenv("BILLING_SUCCESS_URL", "").strip() or None,
        billing_cancel_url=os.getenv("BILLING_CANCEL_URL", "").strip() or None,
        redis_url=os.getenv("REDIS_URL", "").strip() or None,
        cors_origins=_parse_cors_origins(public_base_url),
        trusted_proxy_cidrs=_parse_trusted_proxy_cidrs(),
    )


def clear_settings_cache() -> None:
    get_settings.cache_clear()


def hash_service_api_key(key: str) -> str:
    """Hash for NEW service/admin API keys: v2 HMAC-peppered with the token pepper."""
    return _hash_api_key_v2(key, get_settings().token_hash_pepper)


def hash_service_api_key_v1(key: str) -> str:
    """Legacy v1 hash (plain SHA-256). Kept so stored v1 keys keep verifying."""
    return _hash_api_key(key)


def hash_service_api_key_candidates(key: str) -> list[str]:
    """Every v2 hash a presented key may be stored under, current first.

    Current pepper first, then the legacy pepper (keys issued before
    TOKEN_HASH_PEPPER was set). Used for DB lookup; the row's stored
    version still decides which formula must match.
    """
    return [_hash_api_key_v2(key, pepper) for pepper in token_hash_peppers()]


def verify_service_api_key_hash_migrating(
    key: str, stored_hash: str, stored_version: int | None
) -> tuple[bool, str | None]:
    """Version-aware check, with pepper migration.

    Returns ``(ok, new_hash)``. ``new_hash`` is set when the key
    verified under the legacy pepper: the caller should store it so
    the row migrates to the current pepper. v1 rows verify with plain
    SHA-256; v2 rows with the current pepper, then the legacy pepper.
    An unknown version, or a hash matching only the other version's
    formula, fails closed.
    """
    version = stored_version if stored_version is not None else API_KEY_HASH_VERSION_V1
    if version == API_KEY_HASH_VERSION_V1:
        return hmac.compare_digest(_hash_api_key(key), stored_hash), None
    if version != API_KEY_HASH_VERSION_V2:
        return False, None
    peppers = token_hash_peppers()
    for index, pepper in enumerate(peppers):
        if hmac.compare_digest(_hash_api_key_v2(key, pepper), stored_hash):
            if index == 0:
                return True, None
            return True, _hash_api_key_v2(key, peppers[0])
    return False, None


def verify_service_api_key_hash(key: str, stored_hash: str, stored_version: int | None) -> bool:
    """Version-aware check for a stored DB key hash (see the
    migrating variant for the pepper-migration contract)."""
    ok, _ = verify_service_api_key_hash_migrating(key, stored_hash, stored_version)
    return ok


def api_key_prefix(key: str) -> str:
    """Non-secret prefix for operator identification (never sufficient for auth)."""
    return key[:12] if len(key) >= 12 else key
