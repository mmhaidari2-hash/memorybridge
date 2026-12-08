import base64
import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import receipts
from app.audit import record_audit
from app.auth_context import AuthContext
from app.auth_rate_limit import client_ip
from app.billing import enforce_and_meter
from app.config import get_settings
from app.database import get_db
from app.metrics import metrics
from app.models import MemoryRecord, User, utc_now
from app.rate_limit import rate_limiter
from app.schemas import (
    MemoryDelete,
    MemoryDeleteResponse,
    MemoryListRequest,
    MemoryListResponse,
    MemoryRecall,
    MemoryReceipt,
    MemoryResponse,
    MemorySessionMeta,
    MemoryStore,
    MemoryUpdate,
    MemoryVerifyResponse,
    PublicVerifyRequest,
    PublicVerifyResponse,
)
from app.security import decrypt_text, encrypt_text, hash_token
from app.service_auth import verify_service_api_key

router = APIRouter(tags=["Memory"])

logger = logging.getLogger("memorybridge.memory")

# Generic 404 for every "no such memory session" case. One wording for
# unknown tokens, foreign tokens and missing sessions alike, so the
# response never reveals which of the three happened.
GENERIC_NOT_FOUND = "Memory session not found"

# Expired-row purge batch size (see purge_expired_once). 500 keeps
# each purge transaction short while draining any realistic backlog
# in a handful of commits per 60s tick.
MEMORY_PURGE_BATCH_SIZE = 500


# --- TTL expiry (migration 0016) -------------------------------------------
#
# expires_at NULL = never expires. An expired memory behaves exactly
# like a missing one on every path (recall/verify/update/delete 404,
# list excludes it, public verify answers no_receipt); the row itself
# is removed by purge_expired_once on the lifespan background loop,
# or inline when a store collides with the expired corpse.


def _is_expired(record: MemoryRecord, now: Optional[datetime] = None) -> bool:
    """True iff the record has a TTL and it has passed (<= now)."""
    if record.expires_at is None:
        return False
    return record.expires_at <= (now if now is not None else utc_now())


def _not_expired_filter(now: datetime):
    """Query filter keeping never-expiring and not-yet-expired rows."""
    return or_(
        MemoryRecord.expires_at.is_(None),
        MemoryRecord.expires_at > now,
    )


def _memories_counter_exists(db: Session) -> bool:
    """True iff tenant_subscriptions.memories_count exists at runtime.

    The counter column is added by migration 0014 (a separate slice
    that merges before this one). Until it lands, every decrement
    below is a silent no-op; after it lands, purge/inline deletes
    keep the counter exact. Inspected per call — never cached — so a
    schema change mid-process is picked up on the next purge tick.

    The inspector runs on the session's own connection, never the
    engine: an engine-level inspector checks a connection out of the
    pool and returns it with a rollback, which on a single-connection
    pool (SQLite StaticPool) silently undoes the uncommitted DELETE
    this guard exists to accompany.
    """
    insp = sa_inspect(db.connection())
    if "tenant_subscriptions" not in insp.get_table_names():
        return False
    return any(
        column["name"] == "memories_count"
        for column in insp.get_columns("tenant_subscriptions")
    )


def _decrement_memories_counter(db: Session, tenant_id: str, count: int) -> None:
    """Floored decrement of the 0014 counter for ``count`` deletions.

    No-op when the column does not exist yet (pre-0014 merge). The
    CASE floors at 0 even if the counter ever drifted below the
    number of rows being deleted, so it can never go negative.
    """
    if count <= 0 or not _memories_counter_exists(db):
        return
    db.execute(
        text(
            "UPDATE tenant_subscriptions "
            "SET memories_count = CASE WHEN memories_count > :n "
            "THEN memories_count - :n ELSE 0 END "
            "WHERE tenant_id = :tenant_id"
        ),
        {"n": count, "tenant_id": tenant_id},
    )


def _delete_expired_record(db: Session, record: MemoryRecord) -> None:
    """Delete one expired row inside the caller's transaction.

    Used when a store collides with an expired corpse (same
    idempotency key or session token): expired means not-found, so
    the fresh store must not 409 against a dead row. Flushes so the
    unique constraints are clear before the insert; the caller owns
    the commit. Counter decrement rides the same transaction.
    """
    tenant_id = record.tenant_id
    db.delete(record)
    db.flush()
    _decrement_memories_counter(db, tenant_id, 1)


def purge_expired_once(
    db: Session,
    *,
    batch_size: int = MEMORY_PURGE_BATCH_SIZE,
    now: Optional[datetime] = None,
) -> int:
    """Delete every expired memory row, in batches. Returns the count.

    One call drains the whole backlog: batches of ``batch_size``
    expired rows are deleted and committed one batch at a time, with
    the 0014 memories_count decremented per tenant in the same
    transaction (guarded — a no-op before that column exists). The
    lifespan loop in main.py calls this every 60s; tests call it
    directly. ``now`` is fixed for the whole call so a long drain
    cannot chase its own tail.
    """
    cutoff = now if now is not None else utc_now()
    total = 0
    while True:
        rows = (
            db.query(MemoryRecord.id, MemoryRecord.tenant_id)
            .filter(
                MemoryRecord.expires_at.isnot(None),
                MemoryRecord.expires_at <= cutoff,
            )
            .order_by(MemoryRecord.expires_at.asc())
            .limit(batch_size)
            .all()
        )
        if not rows:
            return total
        per_tenant: dict[str, int] = {}
        for _record_id, tenant_id in rows:
            per_tenant[tenant_id] = per_tenant.get(tenant_id, 0) + 1
        db.query(MemoryRecord).filter(
            MemoryRecord.id.in_([record_id for record_id, _t in rows])
        ).delete(synchronize_session=False)
        for tenant_id, count in per_tenant.items():
            _decrement_memories_counter(db, tenant_id, count)
        db.commit()
        total += len(rows)
        if len(rows) < batch_size:
            return total


def get_user(db: Session, tenant_id: str, user_token: str) -> User:
    """Resolve a tenant user by token hash, auto-creating on first use (upsert)."""
    token_hash = hash_token(user_token)
    user = (
        db.query(User)
        .filter(
            User.tenant_id == tenant_id,
            User.user_token_hash == token_hash,
        )
        .first()
    )
    if user:
        return user

    candidate = User(tenant_id=tenant_id, user_token_hash=token_hash)
    try:
        # Savepoint so a concurrent unique race does not roll back metering.
        with db.begin_nested():
            db.add(candidate)
            db.flush()
        return candidate
    except IntegrityError:
        # The token hash already exists. If it now exists under this tenant,
        # a concurrent insert won the race — return that row, as before.
        existing = (
            db.query(User)
            .filter(
                User.tenant_id == tenant_id,
                User.user_token_hash == token_hash,
            )
            .first()
        )
        if existing is not None:
            return existing
        # Otherwise the hash exists only under a DIFFERENT tenant: the
        # caller is presenting another tenant's user_token. Return the same
        # generic 404 as a missing session, so the response does not reveal
        # whether the token exists elsewhere (previously .one() above
        # raised NoResultFound here, surfacing as a 500).
        if (
            db.query(User)
            .filter(User.user_token_hash == token_hash)
            .first()
            is not None
        ):
            raise HTTPException(
                status_code=404, detail=GENERIC_NOT_FOUND
            ) from None
        # No row with this hash anywhere: a genuinely unexpected conflict.
        raise


def get_existing_user(db: Session, tenant_id: str, user_token: str) -> User:
    """Resolve a tenant user by token hash WITHOUT creating a row.

    Read paths only (P0b, hard test round 2). A single lookup covers
    both the unknown-token and the foreign-token case: either way there
    is no row under (caller tenant, token hash), so both get the
    identical generic 404 — same status, same body, same query path —
    and neither leaves a row behind. Never reveals whether the token
    exists under another tenant. ``store`` keeps using ``get_user``
    (auto-create); these are the only callers.
    """
    user = (
        db.query(User)
        .filter(
            User.tenant_id == tenant_id,
            User.user_token_hash == hash_token(user_token),
        )
        .first()
    )
    if user is None:
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    return user


def get_memory(db: Session, tenant_id: str, user: User, session_token: str) -> MemoryRecord:
    record = (
        db.query(MemoryRecord)
        .filter(
            MemoryRecord.tenant_id == tenant_id,
            MemoryRecord.user_id == user.id,
            MemoryRecord.session_token_hash == hash_token(session_token),
        )
        .first()
    )
    # An expired memory is indistinguishable from a missing one:
    # same generic 404, same audit shape on the read paths above.
    if not record or _is_expired(record):
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    return record


def _audit(
    db: Session,
    auth: AuthContext,
    request: Request,
    *,
    action: str,
    outcome: str,
    resource_id: Optional[str] = None,
) -> None:
    # Autonomous: record_audit opens its own session/commit so this survives
    # any subsequent (or prior) rollback of the request's business transaction.
    record_audit(
        db,
        tenant_id=auth.tenant_id,
        actor_type="service_key",
        actor_id=auth.key_id or auth.key_prefix,
        action=action,
        outcome=outcome,
        resource_type="memory",
        resource_id=resource_id,
        request_id=request.headers.get("X-Request-ID"),
    )
    metrics.incr("memorybridge_requests_total", action=action, outcome=outcome)


def _enforce_and_meter_audited(
    db: Session,
    auth: AuthContext,
    request: Request,
    *,
    action: str,
    creating_memory: bool = False,
) -> None:
    """enforce_and_meter + failed-outcome audit for 402 rejections (402-AUDIT)
    and 403 tenant_not_active rejections (G24, Phase B Wave 1).

    A 402 means the quota/subscription check refused the op before any
    business write happened, so the failure is audited (outcome = the
    402 error code from the exception detail, e.g.
    ``ops_quota_exceeded``) and the exception re-raised unchanged —
    same status, same body, same metering semantics (a refused op
    burns no quota: the increment happens only after all checks pass).
    A 403 ``tenant_not_active`` is audited the same way (outcome =
    ``tenant_not_active``): it is reachable when the tenant stops
    being active between authentication and metering — e.g. an admin
    suspend lands in between — so the refusal must leave the same
    one-row trace a 402 does. The audit write is autonomous
    (``record_audit`` enqueues to the background worker), so it
    survives the caller transaction being discarded. Other
    HTTPExceptions are re-raised without an audit row.
    """
    try:
        enforce_and_meter(db, auth.tenant_id, creating_memory=creating_memory)
    except HTTPException as exc:
        if exc.status_code == 402:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            outcome = detail.get("error") or "quota_exceeded"
            # No resource_id: at the metering call site the session has
            # not been resolved yet (and on store it does not exist yet).
            _audit(db, auth, request, action=action, outcome=outcome)
        elif exc.status_code == 403:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            outcome = detail.get("error") or "tenant_not_active"
            # Same shape as the 402 rows: no resource_id, the session
            # was not resolved before metering.
            _audit(db, auth, request, action=action, outcome=outcome)
        raise


def _resolve_user_for_read(
    db: Session,
    auth: AuthContext,
    request: Request,
    *,
    action: str,
    user_token: str,
) -> User:
    """Read-path user resolution (P0b) + failed-outcome audit (F1a).

    A 404 here means the caller presented an unknown or foreign token.
    The failure is audited (outcome ``not_found``, caller tenant, no
    token anywhere in the row) before the generic 404 propagates.
    """
    try:
        return get_existing_user(db, auth.tenant_id, user_token)
    except HTTPException:
        _audit(db, auth, request, action=action, outcome="not_found")
        raise


def _resolve_memory_for_read(
    db: Session,
    auth: AuthContext,
    request: Request,
    *,
    action: str,
    user: User,
    session_token: str,
) -> MemoryRecord:
    """Read-path session resolution + failed-outcome audit (F1a).

    A 404 here means the session does not exist under this user. The
    session id is not known (only the session token, which must never
    be logged), so the audit row carries ``resource_id=None``.
    """
    try:
        return get_memory(db, auth.tenant_id, user, session_token)
    except HTTPException:
        _audit(db, auth, request, action=action, outcome="not_found")
        raise


# --- Provable-memory receipts (DESIGN.md §2.2/§5) ---------------------------


def _receipt_signing_unavailable_error() -> HTTPException:
    """503 for store/update-with-summary/verify when no signing key is set."""
    return HTTPException(
        status_code=503,
        detail={
            "error": "receipt_signing_unavailable",
            "message": (
                "Receipt signing is not configured on this server "
                "(MEMORYBRIDGE_RECEIPT_SIGNING_KEY is unset). "
                "Set it to store or verify memories."
            ),
        },
    )


def _require_receipt_keyring(
    db: Session,
    auth: AuthContext,
    request: Request,
    *,
    action: str,
    resource_id: Optional[str] = None,
):
    """The configured signing keyring, or 503 + audit row when unset.

    Callers check before any write/metering so a refused op burns no
    quota and leaves no row: store calls this before metering (after the
    idempotent replay, which needs no key), verify before metering and
    before session resolution, update after resolving the record (the
    audit row carries the record id).
    """
    keyring = get_settings().receipt_signing_keyring
    if keyring is None:
        _audit(
            db,
            auth,
            request,
            action=action,
            outcome="receipt_signing_unavailable",
            resource_id=resource_id,
        )
        raise _receipt_signing_unavailable_error()
    return keyring


def _receipt_for_response(record: MemoryRecord):
    """(receipt, receipt_status) for a MemoryResponse.

    A partial receipt (only reachable via manual DB tampering) is never
    surfaced half-filled: it reads as ``(None, "none")``.
    """
    data = receipts.receipt_data_from_record(record)
    if data is None:
        return None, "none"
    return (
        MemoryReceipt(
            content_sha256=data.content_sha256,
            signature=data.signature,
            key_id=data.key_id,
            algorithm=data.algorithm,
            issued_at=receipts.format_issued_at(data.issued_at),
        ),
        "present",
    )


# --- Q7: store idempotency -------------------------------------------------


def _idempotency_key_hash(raw_key: str) -> str:
    """SHA-256 hex of the raw Idempotency-Key. The raw key is never stored."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _idempotency_fingerprint(*, stage: Optional[str], summary: str) -> str:
    """SHA-256 of stage + summary (Q7).

    The NUL separator keeps ("a", "bc") distinct from ("ab", "c").
    Plaintext is never stored — only this hash, so "same payload" is
    checkable without keeping the summary.
    """
    material = f"{stage or ''}\x00{summary}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _derive_idempotent_session_token(
    *, tenant_id: str, user_id: str, key_hash: str
) -> str:
    """Deterministic session token for an idempotent store (Q7).

    Only the session token's hash is stored, so a server-generated token
    is unrecoverable — yet a retry must return the ORIGINAL token (the
    realistic retry carries no client session_token; hard test round 2
    proved exactly that case duplicates). When an Idempotency-Key is
    present and the client supplied no session_token, the token is
    derived as HMAC(server pepper, tenant + user + key hash): it is
    reproducible on replay and unpredictable without the pepper (the
    same server secret that HMACs tokens). A client-supplied
    session_token is always honoured instead — derivation only fills
    the gap the client left open.
    """
    material = hmac.new(
        get_settings().token_hash_pepper,
        f"mb:idem-session:v1:{tenant_id}:{user_id}:{key_hash}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return "sess_" + base64.urlsafe_b64encode(material).rstrip(b"=").decode("ascii")


def _find_idempotent_record(
    db: Session, tenant_id: str, user_id: str, key_hash: str
) -> Optional[MemoryRecord]:
    return (
        db.query(MemoryRecord)
        .filter(
            MemoryRecord.tenant_id == tenant_id,
            MemoryRecord.user_id == user_id,
            MemoryRecord.idempotency_key_hash == key_hash,
        )
        .first()
    )


def _replay_original_store(
    db: Session,
    auth: AuthContext,
    request: Request,
    *,
    record: MemoryRecord,
    user: User,
    session_token: str,
) -> MemoryResponse:
    """Return the original store response for an idempotent replay (Q7).

    The stored summary is decrypted (as in recall) so the response is
    the original one, not a re-serialisation of the replay payload.
    Audited as outcome ``duplicate``: one memory, one ``success`` row —
    the replay is a distinct API operation that returned the stored
    session, and counting it as success would make audit success rows
    exceed stored memories.
    """
    try:
        summary = decrypt_text(
            record.encrypted_content,
            tenant_id=auth.tenant_id,
            user_id=user.id,
            key_version=record.key_version,
        )
    except Exception:
        db.rollback()
        _audit(db, auth, request, action="memory.store", outcome="decrypt_error", resource_id=record.id)
        raise HTTPException(status_code=500, detail="Unable to decrypt memory") from None
    _audit(db, auth, request, action="memory.store", outcome="duplicate", resource_id=record.id)
    # Replay returns the STORED receipt (same signature, same issued_at),
    # never a re-sign — a re-sign would change issued_at.
    receipt, receipt_status = _receipt_for_response(record)
    return MemoryResponse(
        session_token=session_token,
        stage=record.stage,
        summary=summary,
        receipt=receipt,
        receipt_status=receipt_status,
    )


@router.post("/memory/store", response_model=MemoryResponse, status_code=201)
def store_memory(
    payload: MemoryStore,
    request: Request,
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    """Store a memory.

    Idempotency (Q7): send an `Idempotency-Key` header — a client-chosen
    opaque key, e.g. a UUID (use a high-entropy value) — to make a retry
    safe. The key is scoped per (tenant, user):

    - same key + same payload returns the ORIGINAL store response:
      the same session_token, no duplicate row, and no quota consumed
      again. "Same payload" means the same stage + summary and the same
      effective session token (a client-supplied session_token, or the
      server-derived one when none was supplied);
    - same key + a different payload returns 409;
    - a different key stores a second memory.

    Only the SHA-256 hash of the key and a SHA-256 fingerprint of
    stage + summary are stored; the raw key and the plaintext summary
    are never persisted. Concurrent duplicate stores collapse to one
    row via the unique constraint on
    (tenant_id, user_id, idempotency_key_hash).

    TTL: ``ttl_seconds`` (1..315360000) sets expires_at =
    created_at + ttl; omitted means the memory never expires. The
    TTL is not part of the idempotency fingerprint: a replay before
    expiry returns the original response (original expiry included),
    and a replay after expiry finds no live record — the expired
    corpse is removed and the store creates a fresh memory.
    """
    rate_limiter.check(f"api:{auth.tenant_id}")

    idempotency_key = (request.headers.get("Idempotency-Key") or "").strip()
    key_hash = _idempotency_key_hash(idempotency_key) if idempotency_key else None
    fingerprint = (
        _idempotency_fingerprint(stage=payload.stage, summary=payload.summary)
        if idempotency_key
        else None
    )

    user: Optional[User] = None
    session_token: Optional[str] = None
    if idempotency_key:
        # Store auto-creates the user (unchanged). Resolve it before
        # metering: the dedup lookup is scoped per (tenant, user), and a
        # replay must not burn quota. enforce_and_meter() never commits,
        # so if it then raises 402 the user row is rolled back with the
        # session — no user is left behind by a failed store.
        user = get_user(db, auth.tenant_id, payload.user_token)
        session_token = payload.session_token or _derive_idempotent_session_token(
            tenant_id=auth.tenant_id, user_id=user.id, key_hash=key_hash
        )
        existing = _find_idempotent_record(db, auth.tenant_id, user.id, key_hash)
        if existing is not None and _is_expired(existing):
            # Expired = not found: remove the corpse (same transaction,
            # counter-guarded) so this replay stores fresh instead of
            # resurrecting expired content or colliding with the
            # unique idempotency constraint.
            _delete_expired_record(db, existing)
            existing = None
        if existing is not None:
            if (
                existing.idempotency_fingerprint == fingerprint
                and existing.session_token_hash == hash_token(session_token)
            ):
                return _replay_original_store(
                    db,
                    auth,
                    request,
                    record=existing,
                    user=user,
                    session_token=session_token,
                )
            _audit(db, auth, request, action="memory.store", outcome="conflict", resource_id=existing.id)
            raise HTTPException(
                status_code=409,
                detail="Idempotency key reused with a different payload",
            ) from None

    # Fail closed when receipts are disabled: a store must never commit a
    # record without its receipt. Checked before metering so a refused
    # store burns no quota. The idempotent replay above already returned
    # the stored receipt, so this only gates NEW issuance.
    receipt_keyring = _require_receipt_keyring(
        db, auth, request, action="memory.store"
    )

    _enforce_and_meter_audited(db, auth, request, action="memory.store", creating_memory=True)
    if user is None:
        user = get_user(db, auth.tenant_id, payload.user_token)
    if session_token is None:
        session_token = payload.session_token or f"sess_{secrets.token_urlsafe(24)}"
    session_hash = hash_token(session_token)

    # An expired row holding this session token is a corpse, not a
    # conflict: remove it so the store below creates fresh. A live
    # row still falls through to the IntegrityError -> 409 path.
    stale = (
        db.query(MemoryRecord)
        .filter(
            MemoryRecord.tenant_id == auth.tenant_id,
            MemoryRecord.user_id == user.id,
            MemoryRecord.session_token_hash == session_hash,
        )
        .first()
    )
    if stale is not None and _is_expired(stale):
        _delete_expired_record(db, stale)

    encrypted, key_version = encrypt_text(
        payload.summary,
        tenant_id=auth.tenant_id,
        user_id=user.id,
    )
    created_at = utc_now()
    record = MemoryRecord(
        tenant_id=auth.tenant_id,
        user_id=user.id,
        session_token_hash=session_hash,
        stage=payload.stage,
        encrypted_content=encrypted,
        key_version=key_version,
        idempotency_key_hash=key_hash,
        idempotency_fingerprint=fingerprint,
        expires_at=(
            created_at + timedelta(seconds=payload.ttl_seconds)
            if payload.ttl_seconds is not None
            else None
        ),
        created_at=created_at,
        updated_at=created_at,
    )
    db.add(record)
    try:
        # Flush first: the receipt binds record.id, and the receipt must
        # be written in the same transaction as the record, so a store
        # can never commit a record without its receipt.
        db.flush()
        receipt_data = receipts.sign_receipt(
            keyring=receipt_keyring,
            tenant_id=auth.tenant_id,
            user_id=user.id,
            memory_id=record.id,
            summary=payload.summary,
            issued_at=utc_now(),
        )
        record.receipt_content_sha256 = receipt_data.content_sha256
        record.receipt_signature = receipt_data.signature
        record.receipt_key_id = receipt_data.key_id
        record.receipt_algorithm = receipt_data.algorithm
        record.receipt_issued_at = receipt_data.issued_at
        db.commit()
    except IntegrityError:
        # Concurrent inserts racing on uq_memory_tenant_user_session or
        # on uq_memory_idempotency_key (Q7).
        db.rollback()
        if key_hash is not None:
            user = get_user(db, auth.tenant_id, payload.user_token)
            winner = _find_idempotent_record(db, auth.tenant_id, user.id, key_hash)
            if winner is not None and not _is_expired(winner) and (
                winner.idempotency_fingerprint == fingerprint
                and winner.session_token_hash == hash_token(session_token)
            ):
                return _replay_original_store(
                    db,
                    auth,
                    request,
                    record=winner,
                    user=user,
                    session_token=session_token,
                )
        _audit(db, auth, request, action="memory.store", outcome="conflict")
        raise HTTPException(status_code=409, detail="Memory session already exists") from None
    db.refresh(record)

    _audit(db, auth, request, action="memory.store", outcome="success", resource_id=record.id)

    receipt, receipt_status = _receipt_for_response(record)
    return MemoryResponse(
        session_token=session_token,
        stage=record.stage,
        summary=payload.summary,
        receipt=receipt,
        receipt_status=receipt_status,
    )


@router.post("/memory/recall", response_model=MemoryResponse)
def recall_memory(
    payload: MemoryRecall,
    request: Request,
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    rate_limiter.check(f"api:{auth.tenant_id}")
    _enforce_and_meter_audited(db, auth, request, action="memory.recall")
    user = _resolve_user_for_read(
        db, auth, request, action="memory.recall", user_token=payload.user_token
    )
    record = _resolve_memory_for_read(
        db, auth, request, action="memory.recall", user=user, session_token=payload.session_token
    )

    try:
        summary = decrypt_text(
            record.encrypted_content,
            tenant_id=auth.tenant_id,
            user_id=user.id,
            key_version=record.key_version,
        )
    except Exception:
        db.rollback()
        _audit(db, auth, request, action="memory.recall", outcome="decrypt_error", resource_id=record.id)
        raise HTTPException(status_code=500, detail="Unable to decrypt memory") from None

    db.commit()
    _audit(db, auth, request, action="memory.recall", outcome="success", resource_id=record.id)

    # Recall reports stored data; it does not re-verify. A pre-feature
    # memory returns receipt null + "none".
    receipt, receipt_status = _receipt_for_response(record)
    return MemoryResponse(
        session_token=payload.session_token,
        stage=record.stage,
        summary=summary,
        receipt=receipt,
        receipt_status=receipt_status,
    )


@router.post("/memory/verify", response_model=MemoryVerifyResponse)
def verify_memory(
    payload: MemoryRecall,
    request: Request,
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    """Verify a stored memory's receipt (DESIGN.md §5.3).

    Verdicts are data, not HTTP errors: ``tampered``, ``no_receipt`` and
    ``key_unknown`` are all 200. Only transport/auth/config failures use
    error statuses. Verify never re-issues, repairs, or returns the
    summary. Every verdict is audited (``memory.verify``).
    """
    rate_limiter.check(f"api:{auth.tenant_id}")
    # Key check first: before metering (a refused verify burns no quota)
    # and before session resolution (nothing to resolve without the key).
    keyring = _require_receipt_keyring(db, auth, request, action="memory.verify")
    _enforce_and_meter_audited(db, auth, request, action="memory.verify")
    user = _resolve_user_for_read(
        db, auth, request, action="memory.verify", user_token=payload.user_token
    )
    record = _resolve_memory_for_read(
        db, auth, request, action="memory.verify", user=user, session_token=payload.session_token
    )

    try:
        summary = decrypt_text(
            record.encrypted_content,
            tenant_id=auth.tenant_id,
            user_id=user.id,
            key_version=record.key_version,
        )
    except Exception:
        db.rollback()
        _audit(db, auth, request, action="memory.verify", outcome="decrypt_error", resource_id=record.id)
        raise HTTPException(status_code=500, detail="Unable to decrypt memory") from None

    db.commit()

    if not receipts.record_has_receipt(record):
        if all(
            value is None
            for value in (
                record.receipt_content_sha256,
                record.receipt_signature,
                record.receipt_key_id,
                record.receipt_algorithm,
                record.receipt_issued_at,
            )
        ):
            # All five columns NULL: a pre-feature memory.
            _audit(db, auth, request, action="memory.verify", outcome="no_receipt", resource_id=record.id)
            return MemoryVerifyResponse(
                session_token=payload.session_token,
                memory_id=record.id,
                status="no_receipt",
            )
        # Partial receipt — only reachable via manual DB tampering.
        # The hash check still runs when a stored hash exists.
        hash_match = record.receipt_content_sha256 is not None and hmac.compare_digest(
            receipts.content_hash(summary), record.receipt_content_sha256
        )
        _audit(db, auth, request, action="memory.verify", outcome="tampered", resource_id=record.id)
        return MemoryVerifyResponse(
            session_token=payload.session_token,
            memory_id=record.id,
            status="tampered",
            content_hash_match=hash_match,
            signature_valid=False,
            content_sha256=record.receipt_content_sha256,
            key_id=record.receipt_key_id,
            issued_at=(
                receipts.format_issued_at(record.receipt_issued_at)
                if record.receipt_issued_at is not None
                else None
            ),
        )

    stored = receipts.receipt_data_from_record(record)
    outcome = receipts.verify_receipt(
        keyring=keyring,
        tenant_id=auth.tenant_id,
        user_id=user.id,
        memory_id=record.id,
        summary=summary,
        stored=stored,
    )
    if not outcome.key_known:
        status = "key_unknown"
    elif outcome.content_hash_match and outcome.signature_valid:
        status = "valid"
    else:
        status = "tampered"
    _audit(db, auth, request, action="memory.verify", outcome=status, resource_id=record.id)
    return MemoryVerifyResponse(
        session_token=payload.session_token,
        memory_id=record.id,
        status=status,
        content_hash_match=outcome.content_hash_match,
        signature_valid=outcome.signature_valid,
        content_sha256=stored.content_sha256,
        key_id=stored.key_id,
        issued_at=receipts.format_issued_at(stored.issued_at),
    )


def _same_receipt(a: receipts.ReceiptData, b: receipts.ReceiptData) -> bool:
    """True iff two receipts are field-for-field identical.

    Used by public-verify to tell a superseded receipt (genuine, but
    no longer the stored one — the memory was updated since) from
    content tampering under the current receipt (the presented
    receipt IS the stored one, yet the content no longer matches it).
    ``issued_at`` compares via its canonical rendering so a parsed
    payload timestamp and the stored datetime compare exactly.
    """
    return (
        hmac.compare_digest(a.content_sha256, b.content_sha256)
        and hmac.compare_digest(a.signature, b.signature)
        and a.key_id == b.key_id
        and a.algorithm == b.algorithm
        and receipts.format_issued_at(a.issued_at)
        == receipts.format_issued_at(b.issued_at)
    )


@router.post("/memory/public-verify", response_model=PublicVerifyResponse)
def public_verify_memory(
    payload: PublicVerifyRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Verify a PRESENTED receipt without an API key (public verify).

    No auth, no metering — there is no tenant to bill. The per-IP
    rate limit is the abuse control and runs FIRST, before any key
    check or DB lookup. The caller supplies the receipt under test;
    the server verifies it against the CURRENT stored content of the
    record it names (the supplied fields play the role of the "stored"
    receipt in ``receipts.verify_receipt``). Verdicts are data (200):
    ``valid`` (genuine receipt, content unchanged), ``superseded``
    (genuine receipt, but the memory was updated after it was issued —
    it still proves the issuance-time content), ``tampered`` (the
    receipt does not check out, or the stored content no longer
    matches its own current receipt), ``no_receipt``, ``key_unknown``.
    Only config/rate-limit/decrypt failures use error statuses. The
    response never returns memory content, tenant ids, or key
    material. Found-record verdicts are audited as
    ``memory.public_verify`` with actor_type "public"; an unknown
    memory_id writes no audit row (nothing to attribute it to), and
    the key-unset 503 writes none either (no record/tenant known yet).
    """
    # 1. Rate limit FIRST.
    rate_limiter.check(f"public-verify:{client_ip(request)}")

    # 2. Signing key unconfigured -> 503, same body as the authed path.
    keyring = get_settings().receipt_signing_keyring
    if keyring is None:
        raise _receipt_signing_unavailable_error()

    memory_id = str(payload.memory_id)

    def _audit_public(outcome: str, record_id: str, tenant_id: str) -> None:
        # Direct record_audit call (no AuthContext exists on this path);
        # metrics line mirrors routers/memory.py::_audit.
        record_audit(
            db,
            tenant_id=tenant_id,
            actor_type="public",
            actor_id=None,
            action="memory.public_verify",
            outcome=outcome,
            resource_type="memory",
            resource_id=record_id,
            request_id=request.headers.get("X-Request-ID"),
        )
        metrics.incr(
            "memorybridge_requests_total",
            action="memory.public_verify",
            outcome=outcome,
        )

    def _echo(status: str, **booleans) -> PublicVerifyResponse:
        return PublicVerifyResponse(
            memory_id=memory_id,
            status=status,
            content_sha256=payload.content_sha256,
            key_id=payload.key_id,
            issued_at=payload.issued_at,
            **booleans,
        )

    # 3. Global PK lookup — no tenant to scope by. Unknown id -> 200
    # no_receipt with every optional field null, NO audit row. This
    # body is identical (modulo the echoed memory_id) to the
    # receipt-less-record body below, so the endpoint is not an oracle
    # for whether a memory_id exists.
    record = db.query(MemoryRecord).filter(MemoryRecord.id == memory_id).first()
    # An expired memory answers exactly like an unknown id (same
    # no_receipt body, no audit row): expiry must not become an
    # existence oracle either.
    if record is None or _is_expired(record):
        return PublicVerifyResponse(memory_id=memory_id, status="no_receipt")

    # 4. No stored receipt at all -> 200 no_receipt (audited). A
    # partial stored receipt -> 200 tampered (needs the decrypted
    # summary for the hash check, so it falls through to decrypt).
    if not receipts.record_has_receipt(record):
        if all(
            value is None
            for value in (
                record.receipt_content_sha256,
                record.receipt_signature,
                record.receipt_key_id,
                record.receipt_algorithm,
                record.receipt_issued_at,
            )
        ):
            _audit_public("no_receipt", record.id, record.tenant_id)
            return PublicVerifyResponse(memory_id=memory_id, status="no_receipt")

    # 5. Decrypt the stored content. A decrypt failure is a 500, never
    # reported as tampered.
    try:
        summary = decrypt_text(
            record.encrypted_content,
            tenant_id=record.tenant_id,
            user_id=record.user_id,
            key_version=record.key_version,
        )
    except Exception:
        db.rollback()
        _audit_public("decrypt_error", record.id, record.tenant_id)
        raise HTTPException(status_code=500, detail="Unable to decrypt memory") from None

    # 4 (continued). Partial stored receipt: hash check runs when a
    # stored hash exists, signature can never validate.
    if not receipts.record_has_receipt(record):
        hash_match = record.receipt_content_sha256 is not None and hmac.compare_digest(
            receipts.content_hash(summary), record.receipt_content_sha256
        )
        _audit_public("tampered", record.id, record.tenant_id)
        return _echo(
            "tampered", content_hash_match=hash_match, signature_valid=False
        )

    # 6-7. Build a ReceiptData from the SUPPLIED fields and reuse
    # verify_receipt: an unexpected algorithm cannot verify as issued
    # by this server (signature_valid=False inside verify_receipt),
    # and the canonical string is built from the supplied hash — which
    # is exactly what "verify the presented receipt" needs.
    supplied = receipts.ReceiptData(
        content_sha256=payload.content_sha256,
        signature=payload.signature,
        key_id=payload.key_id,
        algorithm=payload.algorithm,
        issued_at=receipts.parse_issued_at(payload.issued_at),
    )
    outcome = receipts.verify_receipt(
        keyring=keyring,
        tenant_id=record.tenant_id,
        user_id=record.user_id,
        memory_id=record.id,
        summary=summary,
        stored=supplied,
    )

    # 8. Map the outcome.
    if not outcome.key_known:
        status = "key_unknown"
    elif outcome.content_hash_match and outcome.signature_valid:
        status = "valid"
    elif outcome.signature_valid and not outcome.content_hash_match:
        # Genuine signature, content no longer matches. Two cases:
        # the memory was legitimately updated after this receipt was
        # issued (the presented receipt is an older, genuine one ->
        # superseded), or the stored content was changed outside the
        # API while this receipt is still the stored one (-> tampered).
        # The stored receipt tells them apart.
        stored = receipts.receipt_data_from_record(record)
        status = "tampered" if _same_receipt(supplied, stored) else "superseded"
    else:
        status = "tampered"
    _audit_public(status, record.id, record.tenant_id)
    return _echo(
        status,
        content_hash_match=outcome.content_hash_match,
        signature_valid=outcome.signature_valid,
    )


@router.post("/memory/update", response_model=MemoryResponse)
@router.put("/memory/update", response_model=MemoryResponse)
def update_memory(
    payload: MemoryUpdate,
    request: Request,
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    rate_limiter.check(f"api:{auth.tenant_id}")
    if payload.summary is None and payload.stage is None:
        raise HTTPException(status_code=400, detail="Nothing to update")

    _enforce_and_meter_audited(db, auth, request, action="memory.update")
    user = _resolve_user_for_read(
        db, auth, request, action="memory.update", user_token=payload.user_token
    )
    record = _resolve_memory_for_read(
        db, auth, request, action="memory.update", user=user, session_token=payload.session_token
    )

    # A new summary needs a new receipt. The check sits after resolution
    # so the audit row carries the record id; metering is transactional
    # (enforce_and_meter reserves inside the open transaction and never
    # commits), so the 503 below — raised before any commit — burns no
    # quota. A stage-only update needs no key: the receipt does not
    # cover stage, so the stored receipt stays valid.
    receipt_keyring = None
    if payload.summary is not None:
        receipt_keyring = _require_receipt_keyring(
            db, auth, request, action="memory.update", resource_id=record.id
        )

    if payload.summary is not None:
        encrypted, key_version = encrypt_text(
            payload.summary,
            tenant_id=auth.tenant_id,
            user_id=user.id,
        )
        record.encrypted_content = encrypted
        record.key_version = key_version
        receipt_data = receipts.sign_receipt(
            keyring=receipt_keyring,
            tenant_id=auth.tenant_id,
            user_id=user.id,
            memory_id=record.id,
            summary=payload.summary,
            issued_at=utc_now(),
        )
        record.receipt_content_sha256 = receipt_data.content_sha256
        record.receipt_signature = receipt_data.signature
        record.receipt_key_id = receipt_data.key_id
        record.receipt_algorithm = receipt_data.algorithm
        record.receipt_issued_at = receipt_data.issued_at
    if payload.stage is not None:
        record.stage = payload.stage

    db.commit()
    db.refresh(record)

    summary = decrypt_text(
        record.encrypted_content,
        tenant_id=auth.tenant_id,
        user_id=user.id,
        key_version=record.key_version,
    )
    _audit(db, auth, request, action="memory.update", outcome="success", resource_id=record.id)

    receipt, receipt_status = _receipt_for_response(record)
    return MemoryResponse(
        session_token=payload.session_token,
        stage=record.stage,
        summary=summary,
        receipt=receipt,
        receipt_status=receipt_status,
    )


@router.post("/memory/delete", response_model=MemoryDeleteResponse)
def delete_memory(
    payload: MemoryDelete,
    request: Request,
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    rate_limiter.check(f"api:{auth.tenant_id}")
    user = _resolve_user_for_read(
        db, auth, request, action="memory.delete", user_token=payload.user_token
    )
    record = _resolve_memory_for_read(
        db, auth, request, action="memory.delete", user=user, session_token=payload.session_token
    )
    record_id = record.id
    db.delete(record)
    db.commit()

    _audit(db, auth, request, action="memory.delete", outcome="success", resource_id=record_id)
    return MemoryDeleteResponse(deleted=True, session_token=payload.session_token)


@router.post("/memory/list", response_model=MemoryListResponse)
def list_memory_sessions(
    payload: MemoryListRequest,
    request: Request,
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    """List session metadata only — never returns decrypted summaries."""
    rate_limiter.check(f"api:{auth.tenant_id}")
    user = _resolve_user_for_read(
        db, auth, request, action="memory.list", user_token=payload.user_token
    )
    base_query = db.query(MemoryRecord).filter(
        MemoryRecord.tenant_id == auth.tenant_id,
        MemoryRecord.user_id == user.id,
        _not_expired_filter(utc_now()),
    )
    if payload.stage is not None:
        base_query = base_query.filter(MemoryRecord.stage == payload.stage)
    total_count = base_query.count()
    records = (
        base_query.order_by(MemoryRecord.updated_at.desc())
        .offset(payload.offset)
        .limit(payload.limit)
        .all()
    )

    # No commit: read paths create nothing (P0b) — there is no
    # auto-created user row to persist any more.
    _audit(db, auth, request, action="memory.list", outcome="success", resource_id=user.id)

    return MemoryListResponse(
        sessions=[
            MemorySessionMeta(
                memory_id=record.id,
                stage=record.stage,
                created_at=record.created_at.isoformat() + "Z",
                updated_at=record.updated_at.isoformat() + "Z",
                has_receipt=receipts.record_has_receipt(record),
            )
            for record in records
        ],
        total_count=total_count,
    )
