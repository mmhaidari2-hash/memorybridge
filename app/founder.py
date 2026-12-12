"""Founder (internal tenant) one-time key delivery.

Internal tenants are seeded by migration with no API key. The key is
delivered exactly once through a short-lived, single-use claim:

1. An admin mints a claim (``POST /v1/admin/tenants/{id}/founder-claim``).
   Only the claim token's HMAC hash is stored; the plaintext token is
   returned once to the admin caller and travels to the founder inside
   a ``/founder-claim#<token>`` link (fragment, so it never reaches
   server logs).
2. The founder opens the link; the page posts the token to
   ``POST /v1/founder/claim``. The claim burns atomically and the
   response carries the API key + recovery codes exactly once.

The API key itself never appears in chat, logs, or files: it exists
only in the claim response rendered in the founder's browser and in
the secure store the founder saves it into. Hash domain separation:
claim tokens use the ``mb-founder-claim-v1:`` prefix with the same
token pepper as recovery codes, so a claim hash can never equal an
API-key or recovery-code hash for the same input.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta
from typing import Optional

from sqlalchemy.orm import Session

from app.audit import record_audit
from app.config import (
    CURRENT_API_KEY_HASH_VERSION,
    api_key_prefix,
    get_settings,
    hash_service_api_key,
)
from app.models import FounderKeyClaim, ServiceApiKey, Tenant, utc_now
from app.recovery_codes import issue_recovery_codes

CLAIM_TTL = timedelta(minutes=15)

_CLAIM_DOMAIN = b"mb-founder-claim-v1:"


def hash_claim_token(token: str) -> str:
    """HMAC-SHA256 hex of the claim token, domain-separated."""
    pepper = get_settings().token_hash_pepper
    message = _CLAIM_DOMAIN + token.strip().encode("utf-8")
    return hmac.new(pepper, message, hashlib.sha256).hexdigest()


def mint_claim(db: Session, tenant: Tenant) -> tuple[str, FounderKeyClaim]:
    """Create a fresh claim for an internal tenant; return (token, row).

    Any prior unclaimed claim for the tenant is removed first, so at
    most one live claim link exists at a time. The plaintext token is
    returned once and never stored. Does NOT commit: the caller owns
    the transaction.
    """
    db.query(FounderKeyClaim).filter(
        FounderKeyClaim.tenant_id == tenant.id,
        FounderKeyClaim.claimed_at.is_(None),
    ).delete(synchronize_session=False)
    token = secrets.token_urlsafe(32)
    claim = FounderKeyClaim(
        tenant_id=tenant.id,
        claim_token_hash=hash_claim_token(token),
        expires_at=utc_now() + CLAIM_TTL,
    )
    db.add(claim)
    db.flush()
    return token, claim


def claim_key(db: Session, token: str) -> Optional[dict]:
    """Burn a claim and issue the tenant's API key + recovery codes.

    Returns the issuance payload on success, ``None`` on any failure
    (unknown, expired, or already-claimed token — indistinguishable
    to the caller, so the endpoint is not an oracle). The burn is a
    single conditional UPDATE, so two concurrent claims cannot both
    issue keys. Does NOT commit: the caller owns the transaction.
    """
    if not token or len(token) > 256:
        return None
    token_hash = hash_claim_token(token)
    claim = (
        db.query(FounderKeyClaim)
        .filter(FounderKeyClaim.claim_token_hash == token_hash)
        .first()
    )
    if claim is None:
        return None
    now = utc_now()
    burned = (
        db.query(FounderKeyClaim)
        .filter(
            FounderKeyClaim.id == claim.id,
            FounderKeyClaim.claimed_at.is_(None),
            FounderKeyClaim.expires_at > now,
        )
        .update({FounderKeyClaim.claimed_at: now}, synchronize_session=False)
    )
    if burned != 1:
        return None
    db.expire(claim, ["claimed_at"])

    tenant = db.query(Tenant).filter(Tenant.id == claim.tenant_id).first()
    if tenant is None or not tenant.is_internal or tenant.status != "active":
        return None

    plaintext_key = f"mbs_{secrets.token_urlsafe(32)}"
    key = ServiceApiKey(
        tenant_id=tenant.id,
        name="founder",
        key_prefix=api_key_prefix(plaintext_key),
        key_hash=hash_service_api_key(plaintext_key),
        key_hash_version=CURRENT_API_KEY_HASH_VERSION,
        status="active",
    )
    db.add(key)
    db.flush()
    recovery_codes = issue_recovery_codes(db, tenant.id, key.id)

    record_audit(
        db,
        tenant_id=tenant.id,
        actor_type="founder_claim",
        actor_id=claim.id,
        action="founder.key_claimed",
        outcome="success",
        resource_type="api_key",
        resource_id=key.id,
    )
    return {
        "tenant_id": tenant.id,
        "slug": tenant.slug,
        "api_key": plaintext_key,
        "key_id": key.id,
        "recovery_codes": recovery_codes,
    }
