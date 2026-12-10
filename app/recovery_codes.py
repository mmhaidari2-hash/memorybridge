"""Recovery codes for key recovery (B6, owner decision O-4 option (a)).

At signup a tenant receives ``RECOVERY_CODE_COUNT`` one-time-use codes
(``XXXX-XXXX-XXXX-XXXX``). Only HMAC-SHA256 hashes are stored — the
plaintext codes are shown once and never stored or logged. A lost API
key is re-issued only after a code is proved and a 24-hour delay has
passed (see ``KeyRecoveryRequest``); the router for that flow is Piece B.

Hash domain separation: recovery codes use the ``mb-recovery-v1:``
prefix, so a recovery-code hash can never equal an API-key hash for the
same input — API keys use ``app.config.hash_service_api_key`` with no
prefix. Both use the same token pepper.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import RecoveryCode

RECOVERY_CODE_COUNT = 8
RECOVERY_DELAY = timedelta(hours=24)
MAX_FAILED_ATTEMPTS = 5
LOCK_MINUTES = 15

_CODE_DOMAIN = b"mb-recovery-v1:"


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """Generate ``count`` codes, each ``XXXX-XXXX-XXXX-XXXX`` (uppercase)."""
    codes = []
    for _ in range(count):
        raw = secrets.token_hex(8)  # 16 hex chars
        groups = [raw[i : i + 4] for i in range(0, 16, 4)]
        codes.append("-".join(groups).upper())
    return codes


def normalize_recovery_code(code: str) -> str:
    """Strip whitespace, drop dashes/spaces, lowercase — for hash/verify."""
    return code.strip().replace("-", "").replace(" ", "").lower()


def hash_recovery_code(code: str) -> str:
    """HMAC-SHA256 hex of the normalized code, domain-separated.

    The ``mb-recovery-v1:`` prefix guarantees this can never equal an
    API-key hash (``hash_service_api_key``) for the same input.
    """
    pepper = get_settings().token_hash_pepper
    message = _CODE_DOMAIN + normalize_recovery_code(code).encode("utf-8")
    return hmac.new(pepper, message, hashlib.sha256).hexdigest()


def hash_recovery_code_candidates(code: str) -> list[str]:
    """Every hash a presented code may be stored under, current first.

    Dual pepper lookup, same contract as token hashes: codes issued
    before TOKEN_HASH_PEPPER was set carry the legacy-pepper hash.
    Codes are single-use, so no rehash is needed — the row is
    consumed on a successful match.
    """
    from app.config import token_hash_peppers

    message = _CODE_DOMAIN + normalize_recovery_code(code).encode("utf-8")
    return [
        hmac.new(pepper, message, hashlib.sha256).hexdigest()
        for pepper in token_hash_peppers()
    ]


def verify_recovery_code(code: str, stored_hash: str) -> bool:
    """Constant-time check of a presented code against a stored hash."""
    matched = False
    for candidate in hash_recovery_code_candidates(code):
        matched = hmac.compare_digest(candidate, stored_hash) or matched
    return matched


def issue_recovery_codes(
    db: Session,
    tenant_id: str,
    api_key_id: str,
    count: int = RECOVERY_CODE_COUNT,
) -> list[str]:
    """Generate ``count`` codes and insert one RecoveryCode row per code.

    Only ``code_hash`` is stored — the plaintext is returned to the
    caller and must be shown once, never stored or logged. Does NOT
    commit: the caller owns the transaction, so a failed signup rolls
    the codes back with the tenant and key.
    """
    codes = generate_recovery_codes(count)
    for code in codes:
        db.add(
            RecoveryCode(
                tenant_id=tenant_id,
                api_key_id=api_key_id,
                code_hash=hash_recovery_code(code),
            )
        )
    return codes
