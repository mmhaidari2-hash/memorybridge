"""Audit-trail read endpoints (PR-C).

Tenants can read their own audit events (GET /v1/audit/events);
operators can read any tenant's (GET /v1/admin/audit/events).
Both are newest-first with the same limit/offset pagination as the
memory list endpoint (limit default 50, max 200) and optional
``action`` / ``since`` / ``until`` filters (ISO-8601, inclusive at
both ends, compared against ``created_at`` in UTC).

Exposed fields are the safe subset of ``AuditEvent``: id,
tenant_id, action, outcome, actor_type, actor_id, resource_type,
resource_id, created_at. The model has no free-text/metadata
column, so no blob can carry secrets; ``request_id`` is excluded
because it echoes a client-supplied header and adds nothing to a
tenant's review. Audit reads do not write audit rows themselves
(like GET /v1/billing/status) — a self-referential trail would
grow on every read and pollute the very pages being reviewed.

Neither endpoint meters quota: reviewing your own security trail
must stay possible with an exhausted quota.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth_context import AuthContext
from app.database import get_db
from app.models import AuditEvent
from app.schemas import AuditEventListResponse, AuditEventResponse
from app.service_auth import verify_admin_api_key, verify_service_api_key

router = APIRouter(tags=["Audit"])


def _parse_timestamp(value: Optional[str], *, param: str) -> Optional[datetime]:
    """ISO-8601 query value -> naive-UTC datetime (the storage form).

    Accepts a trailing ``Z`` or an explicit offset; naive values are
    read as UTC. Anything unparseable is a 422 naming the parameter.
    """
    if value is None:
        return None
    text = value.strip()
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid {param} timestamp; use ISO-8601 (e.g. 2026-12-07T00:00:00Z)",
        ) from None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _to_response(row: AuditEvent) -> AuditEventResponse:
    return AuditEventResponse(
        id=row.id,
        tenant_id=row.tenant_id,
        action=row.action,
        outcome=row.outcome,
        actor_type=row.actor_type,
        actor_id=row.actor_id,
        resource_type=row.resource_type,
        resource_id=row.resource_id,
        created_at=row.created_at.isoformat() + "Z",
    )


def _query_events(
    db: Session,
    *,
    tenant_id: Optional[str],
    action: Optional[str],
    since: Optional[str],
    until: Optional[str],
    limit: int,
    offset: int,
) -> AuditEventListResponse:
    since_dt = _parse_timestamp(since, param="since")
    until_dt = _parse_timestamp(until, param="until")

    query = db.query(AuditEvent)
    if tenant_id is not None:
        query = query.filter(AuditEvent.tenant_id == tenant_id)
    if action:
        query = query.filter(AuditEvent.action == action)
    if since_dt is not None:
        query = query.filter(AuditEvent.created_at >= since_dt)
    if until_dt is not None:
        query = query.filter(AuditEvent.created_at <= until_dt)

    total_count = query.count()
    rows = (
        query.order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return AuditEventListResponse(
        events=[_to_response(row) for row in rows],
        total_count=total_count,
    )


@router.get("/audit/events", response_model=AuditEventListResponse)
def list_own_audit_events(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    action: Optional[str] = Query(default=None),
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    """The caller's own audit events, newest first.

    Scoped to the authenticated tenant by construction — there is
    no parameter that can widen it to another tenant's rows.
    """
    return _query_events(
        db,
        tenant_id=auth.tenant_id,
        action=action,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
    )


@router.get("/admin/audit/events", response_model=AuditEventListResponse)
def list_admin_audit_events(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    tenant_id: Optional[str] = Query(default=None),
    action: Optional[str] = Query(default=None),
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    _admin: str = Depends(verify_admin_api_key),
):
    """Any tenant's audit events (operator view), newest first.

    ``tenant_id`` narrows to one tenant; an unknown tenant_id
    simply matches no rows.
    """
    return _query_events(
        db,
        tenant_id=tenant_id,
        action=action,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
    )
