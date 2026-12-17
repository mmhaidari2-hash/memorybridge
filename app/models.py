import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Index,
)
from sqlalchemy.orm import relationship

from app.database import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Tenant(Base):
    __tablename__ = "tenants"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    name = Column(String(200), nullable=False)
    slug = Column(String(100), unique=True, nullable=False, index=True)
    status = Column(String(32), nullable=False, default="active")
    # Internal (founder/co-founder) tenants: seeded by migration only,
    # never settable through the public API. Internal tenants bypass
    # plan quota/billing enforcement; encryption, receipts, audit and
    # isolation behave exactly as for customer tenants.
    is_internal = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(DateTime, default=utc_now, nullable=False)
    # Soft-delete timestamp. Physical DELETE is forbidden while audit rows exist.
    deleted_at = Column(DateTime, nullable=True)

    users = relationship("User", back_populates="tenant", cascade="all, delete-orphan")
    api_keys = relationship("ServiceApiKey", back_populates="tenant", cascade="all, delete-orphan")
    memories = relationship("MemoryRecord", back_populates="tenant", cascade="all, delete-orphan")
    # No cascade: audit rows must survive tenant deletion (immutable compliance trail).
    audit_events = relationship("AuditEvent", back_populates="tenant")
    subscription = relationship(
        "TenantSubscription",
        back_populates="tenant",
        uselist=False,
        cascade="all, delete-orphan",
    )
    usage_counters = relationship(
        "UsageCounter",
        back_populates="tenant",
        cascade="all, delete-orphan",
    )
    recovery_codes = relationship(
        "RecoveryCode",
        back_populates="tenant",
        cascade="all, delete-orphan",
    )
    key_recovery_requests = relationship(
        "KeyRecoveryRequest",
        back_populates="tenant",
        cascade="all, delete-orphan",
    )


class ServiceApiKey(Base):
    __tablename__ = "service_api_keys"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id = Column(
        String,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String(200), nullable=False)
    key_prefix = Column(String(16), nullable=False, index=True)
    key_hash = Column(String(64), unique=True, nullable=False, index=True)
    # Hash formula version: 1 = legacy plain SHA-256, 2 = HMAC-peppered.
    # Existing rows are v1; new keys are issued as v2 (migration 0009).
    key_hash_version = Column(Integer, nullable=False, default=1)
    status = Column(String(32), nullable=False, default="active")
    created_at = Column(DateTime, default=utc_now, nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)

    tenant = relationship("Tenant", back_populates="api_keys")


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_token_hash", name="uq_users_tenant_token_hash"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id = Column(
        String,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_token_hash = Column(String(64), nullable=False, index=True)
    full_name = Column(String(200), nullable=True)
    created_at = Column(DateTime, default=utc_now, nullable=False)

    tenant = relationship("Tenant", back_populates="users")
    memories = relationship("MemoryRecord", back_populates="user", cascade="all, delete-orphan")


class MemoryRecord(Base):
    __tablename__ = "memory_records"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "user_id",
            "session_token_hash",
            name="uq_memory_tenant_user_session",
        ),
        # Q7 store idempotency: one row per (tenant, user, key hash).
        # Nullable so pre-idempotency rows (and stores without a key)
        # stay NULL; NULLs are distinct under a unique constraint on
        # both Postgres and SQLite, so they never collide.
        UniqueConstraint(
            "tenant_id",
            "user_id",
            "idempotency_key_hash",
            name="uq_memory_idempotency_key",
        ),
        Index("ix_memory_tenant_user", "tenant_id", "user_id"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id = Column(
        String,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    session_token_hash = Column(String(64), nullable=False, index=True)
    stage = Column(String(100), nullable=True)
    encrypted_content = Column(Text, nullable=False)
    key_version = Column(Integer, nullable=False, default=1)
    # Q7: SHA-256 hex of the raw Idempotency-Key (raw key never stored)
    # and SHA-256 fingerprint of stage + summary (plaintext never stored).
    idempotency_key_hash = Column(String(64), nullable=True)
    idempotency_fingerprint = Column(String(64), nullable=True)
    # Provable-memory receipt (DESIGN.md §3.2): all five are either set
    # or NULL. Never write or return a partial receipt.
    receipt_content_sha256 = Column(String(64), nullable=True)
    receipt_signature = Column(String(64), nullable=True)
    receipt_key_id = Column(String(32), nullable=True)
    receipt_algorithm = Column(String(32), nullable=True)
    receipt_issued_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utc_now, nullable=False)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    tenant = relationship("Tenant", back_populates="memories")
    user = relationship("User", back_populates="memories")


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_tenant_created", "tenant_id", "created_at"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    # RESTRICT (default): tenant delete must not wipe the audit trail.
    tenant_id = Column(
        String,
        ForeignKey("tenants.id"),
        nullable=False,
        index=True,
    )
    actor_type = Column(String(32), nullable=False)
    actor_id = Column(String(64), nullable=True)
    action = Column(String(64), nullable=False)
    resource_type = Column(String(64), nullable=True)
    resource_id = Column(String(64), nullable=True)
    outcome = Column(String(32), nullable=False)
    request_id = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=utc_now, nullable=False)

    tenant = relationship("Tenant", back_populates="audit_events")


class Plan(Base):
    """Sellable commercial plan with hard monthly quotas."""

    __tablename__ = "plans"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    code = Column(String(64), unique=True, nullable=False, index=True)
    name = Column(String(120), nullable=False)
    monthly_price_cents = Column(Integer, nullable=False, default=0)
    currency = Column(String(8), nullable=False, default="usd")
    monthly_ops_limit = Column(Integer, nullable=False)
    max_memories = Column(Integer, nullable=False)
    stripe_price_id = Column(String(120), nullable=True)
    is_public = Column(Integer, nullable=False, default=1)  # 1/0 for SQLite-friendly bool
    created_at = Column(DateTime, default=utc_now, nullable=False)

    subscriptions = relationship("TenantSubscription", back_populates="plan")


class TenantSubscription(Base):
    __tablename__ = "tenant_subscriptions"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id = Column(
        String,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    plan_id = Column(String, ForeignKey("plans.id"), nullable=False, index=True)
    status = Column(String(32), nullable=False, default="active")  # active|past_due|canceled
    stripe_customer_id = Column(String(120), nullable=True, index=True)
    stripe_subscription_id = Column(String(120), nullable=True, index=True)
    current_period_start = Column(DateTime, nullable=False, default=utc_now)
    current_period_end = Column(DateTime, nullable=True)
    # Monotonic Stripe event.created watermark — drops out-of-order / stale webhooks.
    last_stripe_event_ts = Column(Integer, nullable=False, default=0)
    # O(1) stored-memory counter (migration 0014): maintained
    # transactionally by the store/delete paths so quota checks never
    # COUNT(*) memory_records. Invariant: equals the tenant's
    # memory_records row count (deletes are hard deletes).
    memories_count = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, default=utc_now, nullable=False)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    tenant = relationship("Tenant", back_populates="subscription")
    plan = relationship("Plan", back_populates="subscriptions")


class UsageCounter(Base):
    """Monthly usage bucket per tenant. Period key format: YYYY-MM (UTC)."""

    __tablename__ = "usage_counters"
    __table_args__ = (
        UniqueConstraint("tenant_id", "period_key", name="uq_usage_tenant_period"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id = Column(
        String,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    period_key = Column(String(7), nullable=False, index=True)
    ops_count = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    tenant = relationship("Tenant", back_populates="usage_counters")


class RecoveryCode(Base):
    """One-time-use recovery code (B6, O-4 option (a)).

    Only the HMAC hash is stored — the plaintext code is shown once at
    signup and never stored or logged. A code is spent by setting
    ``used_at``; codes replaced at re-issue time are marked
    ``superseded_at``. ``code_hash`` is unique so the same code can
    never be issued twice.
    """

    __tablename__ = "recovery_codes"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id = Column(
        String,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    api_key_id = Column(
        String,
        ForeignKey("service_api_keys.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    code_hash = Column(String(64), unique=True, nullable=False, index=True)
    used_at = Column(DateTime, nullable=True)
    superseded_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utc_now, nullable=False)

    tenant = relationship("Tenant", back_populates="recovery_codes")


class FounderKeyClaim(Base):
    """One-time key-delivery claim for internal (founder) tenants.

    Only the HMAC hash of the claim token is stored. A claim is
    single-use and short-lived; claiming issues the tenant's API key
    and recovery codes exactly once (see ``app.founder``).
    """

    __tablename__ = "founder_key_claims"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id = Column(
        String,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    claim_token_hash = Column(String(64), nullable=False, unique=True, index=True)
    expires_at = Column(DateTime, nullable=False)
    claimed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utc_now, nullable=False)


class KeyRecoveryRequest(Base):
    """One key-recovery attempt (B6, O-4 option (a)).

    ``status`` moves awaiting_code -> pending_delay -> completed |
    cancelled. A locked request stays awaiting_code with ``locked_until``
    set. ``available_at`` is the end of the 24-hour delay, set when a
    code is proved; ``code_hash_used`` records which code proved it.
    """

    __tablename__ = "key_recovery_requests"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id = Column(
        String,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    api_key_id = Column(
        String,
        ForeignKey("service_api_keys.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status = Column(String(32), nullable=False, default="awaiting_code")
    failed_attempts = Column(Integer, nullable=False, default=0)
    locked_until = Column(DateTime, nullable=True)
    code_hash_used = Column(String(64), nullable=True)
    requested_at = Column(DateTime, default=utc_now, nullable=False)
    available_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    cancelled_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utc_now, nullable=False)

    tenant = relationship("Tenant", back_populates="key_recovery_requests")


class StripeWebhookEvent(Base):
    """Processed Stripe event IDs for idempotent webhook handling."""

    __tablename__ = "stripe_webhook_events"

    id = Column(String, primary_key=True)  # Stripe evt_...
    event_type = Column(String(64), nullable=False, index=True)
    created_at = Column(DateTime, default=utc_now, nullable=False)


class StripeWebhookInbox(Base):
    """Durable webhook inbox — survive process restarts before background work runs.

    ``status`` moves pending -> processing -> processed | failed. The
    recovery sweeper (app.stripe_billing.sweep_inbox_once) re-runs rows
    stuck in pending/failed: ``attempts`` counts processing attempts,
    ``last_error`` keeps the most recent failure, and ``updated_at``
    stamps the last attempt so exponential backoff can be computed.
    """

    __tablename__ = "stripe_webhook_inbox"

    id = Column(String, primary_key=True)  # Stripe evt_...
    event_type = Column(String(64), nullable=False, index=True)
    payload = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="pending", index=True)
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utc_now, nullable=False)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now, nullable=True)


class ArchiveSession(Base):
    __tablename__ = "archive_sessions"
    id = Column(String, primary_key=True)  # public session id shown on card
    tenant_id = Column(String, ForeignKey("tenants.id"), nullable=False, index=True)
    title = Column(String(200), nullable=False, default="Archived conversation")
    created_at = Column(DateTime, default=utc_now, nullable=False)
    closed_at = Column(DateTime, nullable=True)


class ArchiveTurn(Base):
    __tablename__ = "archive_turns"
    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String, ForeignKey("archive_sessions.id"), nullable=False, index=True)
    seq = Column(Integer, nullable=False)
    role = Column(String(20), nullable=False)
    text = Column(Text, nullable=False)  # full turn text, never summary
    created_at = Column(DateTime, default=utc_now, nullable=False)


class ArchivePhoto(Base):
    __tablename__ = "archive_photos"
    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String, ForeignKey("archive_sessions.id"), nullable=False, index=True)
    filename = Column(String(200), nullable=False)
    content_type = Column(String(100), nullable=False, default="image/jpeg")
    data_b64 = Column(Text, nullable=False)
    created_at = Column(DateTime, default=utc_now, nullable=False)
