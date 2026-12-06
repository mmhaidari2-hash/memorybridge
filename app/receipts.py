"""Provable-memory receipts: HMAC-SHA256 signing over a canonical string.

Pure functions — no FastAPI, no DB, no env reads. The keyring comes from
``get_settings()`` (see app/config.py). Design: DESIGN.md §1/§4.

Pinned clarification (owner): when verifying, the canonical string is
built from the STORED content hash, not the recomputed one. That keeps the
two booleans independently diagnostic: a content-only tamper yields
``(content_hash_match=False, signature_valid=True)``; a signature-only
tamper yields ``(True, False)``; a hash-field tamper yields
``(False, False)``.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from app.config import ReceiptSigningKeyring

RECEIPT_ALGORITHM = "hmac-sha256-v1"
RECEIPT_DOMAIN = "mb-receipt:v1"
RECEIPT_KEY_ID_PREFIX = "receipt-v"


@dataclass(frozen=True)
class ReceiptData:
    """The five receipt column values, exactly as stored on MemoryRecord."""

    content_sha256: str
    signature: str
    key_id: str
    algorithm: str
    issued_at: datetime


@dataclass(frozen=True)
class VerifyOutcome:
    content_hash_match: bool
    # None when the receipt's key version is not in the keyring: the
    # signature cannot be checked at all, which is not the same as failing.
    signature_valid: Optional[bool]
    key_known: bool


def content_hash(summary: str) -> str:
    """SHA-256 hex of the PLAINTEXT summary UTF-8 bytes (§1.2)."""
    return hashlib.sha256(summary.encode("utf-8")).hexdigest()


def format_issued_at(dt: datetime) -> str:
    """Render a receipt instant as YYYY-MM-DDTHH:MM:SS.ffffffZ (§1.3)."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_issued_at(value: str) -> datetime:
    """Parse a supplied receipt instant to naive UTC.

    Accepts the §1.3 rendering (``...Z``, with or without microseconds)
    and any other parseable ISO-8601 timestamp; a naive value is read
    as UTC, an offset value is converted to UTC. Raises ValueError on
    anything unparseable. The canonical string is always rendered via
    ``format_issued_at``, so the parse is normalised, not trusted raw.
    """
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def canonical_string(
    *,
    key_id: str,
    tenant_id: str,
    user_id: str,
    memory_id: str,
    content_sha256_hex: str,
    issued_at: datetime,
) -> bytes:
    """The exact six-line canonical string (§1.3), UTF-8, no trailing newline."""
    return "\n".join(
        [
            RECEIPT_DOMAIN,
            key_id,
            tenant_id,
            user_id,
            memory_id,
            content_sha256_hex,
            format_issued_at(issued_at),
        ]
    ).encode("utf-8")


def key_id_for_version(version: int) -> str:
    return f"{RECEIPT_KEY_ID_PREFIX}{version}"


_KEY_ID_RE = re.compile(r"^receipt-v(\d+)$")


def parse_key_id(key_id: str) -> Optional[int]:
    """``receipt-v{n}`` -> n; anything else -> None."""
    if not isinstance(key_id, str):
        return None
    match = _KEY_ID_RE.match(key_id)
    if match is None:
        return None
    return int(match.group(1))


def sign_receipt(
    *,
    keyring: ReceiptSigningKeyring,
    tenant_id: str,
    user_id: str,
    memory_id: str,
    summary: str,
    issued_at: datetime,
) -> ReceiptData:
    """Issue a receipt for a summary, signed with the keyring's active key."""
    version = keyring.active_version
    key_id = key_id_for_version(version)
    key = keyring.get(version)
    digest = content_hash(summary)
    canonical = canonical_string(
        key_id=key_id,
        tenant_id=tenant_id,
        user_id=user_id,
        memory_id=memory_id,
        content_sha256_hex=digest,
        issued_at=issued_at,
    )
    signature = hmac.new(key, canonical, hashlib.sha256).hexdigest()
    return ReceiptData(
        content_sha256=digest,
        signature=signature,
        key_id=key_id,
        algorithm=RECEIPT_ALGORITHM,
        issued_at=issued_at,
    )


def verify_receipt(
    *,
    keyring: ReceiptSigningKeyring,
    tenant_id: str,
    user_id: str,
    memory_id: str,
    summary: str,
    stored: ReceiptData,
) -> VerifyOutcome:
    """Recompute the content hash and the HMAC; compare both constant-time.

    The canonical string is built from the STORED content hash (pinned
    clarification above), so a hash-field tamper fails both checks while
    a content-only tamper fails only the hash check. An algorithm this
    server did not issue can never verify (signature_valid=False).
    """
    recomputed = content_hash(summary)
    hash_match = hmac.compare_digest(recomputed, stored.content_sha256)
    version = parse_key_id(stored.key_id)
    if version is None:
        return VerifyOutcome(
            content_hash_match=hash_match, signature_valid=None, key_known=False
        )
    try:
        key = keyring.get(version)
    except RuntimeError:
        return VerifyOutcome(
            content_hash_match=hash_match, signature_valid=None, key_known=False
        )
    if stored.algorithm != RECEIPT_ALGORITHM:
        return VerifyOutcome(
            content_hash_match=hash_match, signature_valid=False, key_known=True
        )
    canonical = canonical_string(
        key_id=stored.key_id,
        tenant_id=tenant_id,
        user_id=user_id,
        memory_id=memory_id,
        content_sha256_hex=stored.content_sha256,
        issued_at=stored.issued_at,
    )
    expected = hmac.new(key, canonical, hashlib.sha256).hexdigest()
    return VerifyOutcome(
        content_hash_match=hash_match,
        signature_valid=hmac.compare_digest(expected, stored.signature),
        key_known=True,
    )


def record_has_receipt(record: Any) -> bool:
    """True iff all five receipt columns are set (§3.2 invariant)."""
    return all(
        [
            record.receipt_content_sha256 is not None,
            record.receipt_signature is not None,
            record.receipt_key_id is not None,
            record.receipt_algorithm is not None,
            record.receipt_issued_at is not None,
        ]
    )


def receipt_data_from_record(record: Any) -> Optional[ReceiptData]:
    """Stored receipt as ReceiptData, or None when absent OR partial.

    A partial receipt (only reachable via manual DB tampering) is never
    surfaced half-filled: recall sees it as no receipt, verify as tampered.
    """
    if not record_has_receipt(record):
        return None
    return ReceiptData(
        content_sha256=record.receipt_content_sha256,
        signature=record.receipt_signature,
        key_id=record.receipt_key_id,
        algorithm=record.receipt_algorithm,
        issued_at=record.receipt_issued_at,
    )
