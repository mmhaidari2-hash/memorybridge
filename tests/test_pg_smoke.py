"""Postgres smoke test (B3, C-05/G16): boot the app against real Postgres.

PG mode only (MB_TEST_USE_POSTGRES=1); skipped otherwise. Exercises
store -> recall -> list end-to-end through the HTTP API and asserts
alembic_version is at the migration chain's current head.
"""

import pytest
from sqlalchemy import create_engine, text

from alembic.config import Config
from alembic.script import ScriptDirectory

from tests.conftest import (
    ADMIN_HEADERS,
    PG_URL,
    USE_POSTGRES,
    api_client,  # noqa: F401  (fixture)
    client,
)

# No pinned head: the smoke test asserts the DB version equals the
# migration chain's CURRENT head, read from the chain itself. A pinned
# revision broke twice (0009 -> 0010 in test_backup_restore, fixed by
# the same dynamic check there; 0010 -> 0011 here) — pinning the head
# re-breaks on every migration that lands.

pg_only = pytest.mark.skipif(
    not USE_POSTGRES,
    reason="needs MB_TEST_USE_POSTGRES=1 (opt-in Postgres test)",
)


def _head_revision() -> str:
    cfg = Config("alembic.ini")
    return ScriptDirectory.from_config(cfg).get_current_head()


@pg_only
def test_pg_store_recall_list_end_to_end(api_client):
    """store -> recall -> list against Postgres, schema at head."""
    # Schema check first: PG-mode conftest built this DB with
    # `alembic upgrade head`, so the version row must already be head.
    engine = create_engine(PG_URL)
    with engine.connect() as conn:
        version = conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
    assert version == _head_revision()

    tenant = client.post(
        "/v1/admin/tenants",
        json={"name": "pg-smoke", "slug": "pg-smoke"},
        headers=ADMIN_HEADERS,
    )
    assert tenant.status_code == 201, tenant.text
    tenant_id = tenant.json()["id"]

    key = client.post(
        f"/v1/admin/tenants/{tenant_id}/keys",
        json={"name": "smoke"},
        headers=ADMIN_HEADERS,
    )
    assert key.status_code == 201, key.text
    headers = {"X-MemoryBridge-Key": key.json()["api_key"]}

    user_token = client.post(
        "/v1/auth/token",
        json={"full_name": "Smoke User"},
        headers=headers,
    ).json()["user_token"]

    stored = client.post(
        "/v1/memory/store",
        json={
            "user_token": user_token,
            "stage": "onboarding",
            "summary": "Postgres smoke memory",
        },
        headers=headers,
    )
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]

    recalled = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["summary"] == "Postgres smoke memory"

    listed = client.post(
        "/v1/memory/list",
        json={"user_token": user_token},
        headers=headers,
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["total_count"] == 1
    assert listed.json()["sessions"][0]["stage"] == "onboarding"
