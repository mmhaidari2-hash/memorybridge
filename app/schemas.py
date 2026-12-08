from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app import receipts


class TokenCreate(BaseModel):
    full_name: Optional[str] = Field(default=None, max_length=200)


class TokenResponse(BaseModel):
    user_token: str
    full_name: Optional[str] = None


class MemoryStore(BaseModel):
    user_token: str = Field(min_length=16, max_length=256)
    session_token: Optional[str] = Field(default=None, min_length=16, max_length=256)
    stage: Optional[str] = Field(default=None, max_length=100)
    summary: str = Field(min_length=1, max_length=100_000)


class MemoryRecall(BaseModel):
    user_token: str = Field(min_length=16, max_length=256)
    session_token: str = Field(min_length=16, max_length=256)


class MemoryUpdate(BaseModel):
    user_token: str = Field(min_length=16, max_length=256)
    session_token: str = Field(min_length=16, max_length=256)
    stage: Optional[str] = Field(default=None, max_length=100)
    summary: Optional[str] = Field(default=None, min_length=1, max_length=100_000)


class MemoryDelete(BaseModel):
    user_token: str = Field(min_length=16, max_length=256)
    session_token: str = Field(min_length=16, max_length=256)


class MemoryReceipt(BaseModel):
    content_sha256: str  # 64-char lowercase hex of the plaintext summary
    signature: str  # 64-char lowercase hex HMAC-SHA256 over §1.3 canonical string
    key_id: str  # e.g. "receipt-v1"
    algorithm: str  # "hmac-sha256-v1"
    issued_at: str  # ISO-8601 UTC with Z, §1.3 rendering


class MemoryResponse(BaseModel):
    session_token: str
    stage: Optional[str] = None
    summary: str
    receipt: Optional[MemoryReceipt] = None
    receipt_status: str = "none"  # "present" | "none"


class MemoryVerifyResponse(BaseModel):
    session_token: str
    memory_id: str
    status: str  # "valid" | "tampered" | "no_receipt" | "key_unknown"
    content_hash_match: Optional[bool] = None
    signature_valid: Optional[bool] = None
    content_sha256: Optional[str] = None  # stored hash, when a receipt exists
    key_id: Optional[str] = None  # stored key id, when a receipt exists
    issued_at: Optional[str] = None  # stored issued_at, when a receipt exists


class PublicVerifyRequest(BaseModel):
    """A receipt presented for public (unauthenticated) verification.

    Strict format validation only: memory_id must parse as a UUID, the
    two hashes must be 64 lowercase hex chars, issued_at must parse as
    an ISO-8601 timestamp. key_id is deliberately NOT format-validated:
    any non-empty string is accepted and a non-matching version
    resolves to ``key_unknown`` at verify time. algorithm defaults to
    "hmac-sha256-v1"; an unexpected value verifies as ``tampered``,
    never as a 422.
    """

    memory_id: UUID
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    signature: str = Field(pattern=r"^[0-9a-f]{64}$")
    key_id: str = Field(min_length=1, max_length=64)
    issued_at: str
    algorithm: str = "hmac-sha256-v1"

    @field_validator("issued_at")
    @classmethod
    def _issued_at_must_parse(cls, value: str) -> str:
        try:
            receipts.parse_issued_at(value)
        except (ValueError, TypeError):
            raise ValueError("issued_at must be an ISO-8601 UTC timestamp") from None
        return value


class PublicVerifyResponse(BaseModel):
    """Public verify verdict. Never carries memory content: no
    session_token, no summary, no stage, no user_token. content_sha256
    / key_id / issued_at ECHO the supplied receipt fields (the receipt
    under test); they are null only for ``no_receipt``."""

    memory_id: str
    status: str  # "valid" | "superseded" | "tampered" | "no_receipt" | "key_unknown"
    content_hash_match: Optional[bool] = None
    signature_valid: Optional[bool] = None
    content_sha256: Optional[str] = None
    key_id: Optional[str] = None
    issued_at: Optional[str] = None


class MemoryDeleteResponse(BaseModel):
    deleted: bool
    session_token: str


class MemoryListRequest(BaseModel):
    user_token: str = Field(min_length=16, max_length=256)
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class MemorySessionMeta(BaseModel):
    memory_id: str
    stage: Optional[str] = None
    created_at: str
    updated_at: str
    has_receipt: bool = False  # True iff all five receipt columns are set


class MemoryListResponse(BaseModel):
    sessions: List[MemorySessionMeta]
    total_count: int


class TenantCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    slug: str = Field(min_length=2, max_length=100, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class TenantResponse(BaseModel):
    id: str
    name: str
    slug: str
    status: str
    deleted_at: Optional[str] = None


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class ApiKeyCreatedResponse(BaseModel):
    id: str
    tenant_id: str
    name: str
    key_prefix: str
    api_key: str
    status: str


class ApiKeyResponse(BaseModel):
    id: str
    tenant_id: str
    name: str
    key_prefix: str
    key_hash_version: int = 1
    status: str
    created_at: str
    revoked_at: Optional[str] = None
    last_used_at: Optional[str] = None


class PlanInfo(BaseModel):
    code: str
    name: str
    monthly_price_cents: int
    currency: str
    monthly_ops_limit: int
    max_memories: int


class BillingStatusResponse(BaseModel):
    tenant_id: str
    plan_code: str
    plan_name: str
    status: str
    monthly_price_cents: int
    currency: str
    period_key: str
    ops_used: int
    ops_limit: int
    ops_remaining: int
    memories_used: int
    memories_limit: int
    memories_remaining: int
    upgrade_required: bool


class CheckoutRequest(BaseModel):
    plan_code: str = Field(pattern=r"^(starter|growth)$")
    customer_email: Optional[str] = Field(default=None, max_length=320)


class CheckoutResponse(BaseModel):
    # Checkout flow: redirect the customer to checkout_url with session_id.
    # In-place upgrade flow (action "subscription_modified" / "no_change"):
    # no Checkout Session exists, so both are None and subscription_id
    # identifies the modified subscription instead.
    checkout_url: Optional[str] = None
    session_id: Optional[str] = None
    plan_code: str
    subscription_id: Optional[str] = None
    # "checkout" | "subscription_modified" | "no_change"
    action: str = "checkout"


class AssignPlanRequest(BaseModel):
    plan_code: str = Field(pattern=r"^(free|starter|growth)$")


class SignupRequest(BaseModel):
    company_name: str = Field(min_length=2, max_length=200)
    slug: str = Field(min_length=2, max_length=100, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    email: str = Field(min_length=5, max_length=320)
    plan_code: str = Field(default="free", pattern=r"^(free|starter|growth)$")


class SignupResponse(BaseModel):
    tenant_id: str
    slug: str
    plan_code: str
    api_key: str
    # B6 key recovery (O-4 option (a)): the id of the issued key and the
    # one-time-use recovery codes, shown once at signup.
    key_id: str = ""
    recovery_codes: list[str] = Field(default_factory=list)
    checkout_url: Optional[str] = None
    session_id: Optional[str] = None
    message: str


class RecoveryStartRequest(BaseModel):
    slug: str
    key_id: str


class RecoveryStartResponse(BaseModel):
    recovery_request_id: str
    status: str
    message: str


class RecoveryProveRequest(BaseModel):
    code: str = Field(min_length=1, max_length=64)


class RecoveryProveResponse(BaseModel):
    recovery_request_id: str
    status: str
    available_at: Optional[str] = None
    message: str


class RecoveryCancelRequest(BaseModel):
    # A recovery code proving ownership; alternative to the old API key
    # (Piece B decides which auth path was used).
    code: Optional[str] = None


class RecoveryStatusResponse(BaseModel):
    recovery_request_id: str
    status: str
    available_at: Optional[str] = None
    failed_attempts: int = 0
    locked_until: Optional[str] = None


class RecoveryCompleteResponse(BaseModel):
    tenant_id: str
    key_id: str
    api_key: str
    recovery_codes: list[str]
    old_key_id: str
    message: str


class BillingConfigResponse(BaseModel):
    stripe_enabled: bool
    public_plans: list[str]
    signup_enabled: bool


# --- Self-serve key management + audit read (PR-C) --------------------------


class SelfServeKeyRotateResponse(BaseModel):
    """New key issued by POST /v1/auth/keys/rotate.

    Mirrors the signup issuance shape: the plaintext ``api_key`` and
    the fresh ``recovery_codes`` are returned ONCE, in this response
    only — only hashes are stored.
    """

    tenant_id: str
    key_id: str
    api_key: str
    key_prefix: str
    recovery_codes: list[str]
    message: str


class SelfServeKeyRevokeResponse(BaseModel):
    """Result of POST /v1/auth/keys/revoke.

    ``recovery_request_id`` identifies the recovery request left open
    for the revoked key: proving one of its recovery codes starts the
    24-hour delay after which a replacement key can be issued.
    """

    key_id: str
    status: str
    recovery_request_id: Optional[str] = None
    message: str


class EmergencyRevokeRequest(BaseModel):
    slug: str
    key_id: str
    recovery_code: str = Field(min_length=1, max_length=64)


class EmergencyRevokeResponse(BaseModel):
    """Result of POST /v1/key-recovery/emergency-revoke.

    The key is already revoked when this returns; ``completes_at``
    is when the replacement key becomes issuable via
    POST /v1/key-recovery/{recovery_request_id}/complete.
    """

    revoked: bool
    key_id: str
    recovery_request_id: str
    status: str
    completes_at: Optional[str] = None
    message: str


class OwnerRecoveryStatusResponse(BaseModel):
    """Owner view of a pending recovery (GET /v1/key-recovery/status).

    ``completes_at`` is the end of the 24-hour delay; it is null
    while the request still awaits a recovery code.
    """

    recovery_pending: bool
    recovery_request_id: Optional[str] = None
    status: Optional[str] = None
    requested_at: Optional[str] = None
    completes_at: Optional[str] = None


class AuditEventResponse(BaseModel):
    """One audit row as exposed by the audit-read endpoints.

    ``AuditEvent`` has no free-text/metadata column, so there is no
    blob that could carry secrets; ``request_id`` (a client-supplied
    header value) is deliberately not exposed.
    """

    id: str
    tenant_id: str
    action: str
    outcome: str
    actor_type: str
    actor_id: Optional[str] = None
    resource_type: Optional[str] = None
    resource_id: Optional[str] = None
    created_at: str


class AuditEventListResponse(BaseModel):
    events: List[AuditEventResponse]
    total_count: int
