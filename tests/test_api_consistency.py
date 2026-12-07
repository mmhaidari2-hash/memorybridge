"""API consistency fixes from the 7 Dec 2026 company simulation.

Two warts the simulation exposed against the live API:

1. ``POST /v1/memory/update`` returned 405 — update was the only
   memory operation registered as PUT while store/recall/verify/
   delete/list are all POST. POST is now accepted alongside PUT
   (PUT kept for compatibility).
2. A 422 for an oversized ``summary`` echoed the entire submitted
   payload back (~100 KB error body). Long string values in
   validation-error payloads are now truncated to a short preview;
   token redaction is unchanged.
"""

import os

# conftest.py pins SERVICE_API_KEYS for the whole suite; reuse its key
# rather than fighting it with a module-local one.
SERVICE_API_KEY = os.environ["SERVICE_API_KEYS"].split(",")[0].strip()
SERVICE_HEADERS = {"X-MemoryBridge-Key": SERVICE_API_KEY}

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.billing import ensure_plans
from app.config import clear_settings_cache
from app.database import Base, get_db, set_session_factory
from app.rate_limit import rate_limiter
from main import app

clear_settings_cache()
rate_limiter.reset()

engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base.metadata.create_all(bind=engine)

set_session_factory(TestingSessionLocal)


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = override_get_db
client = TestClient(app)

USER_TOKEN = "consistency-user-token-0001"


def reset_database():
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    rate_limiter.reset()
    with TestingSessionLocal() as db:
        ensure_plans(db)


def _store(summary="original fact"):
    response = client.post(
        "/v1/memory/store",
        json={"user_token": USER_TOKEN, "summary": summary},
        headers=SERVICE_HEADERS,
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_post_update_is_accepted_like_other_memory_ops():
    reset_database()
    stored = _store()
    response = client.post(
        "/v1/memory/update",
        json={
            "user_token": USER_TOKEN,
            "session_token": stored["session_token"],
            "summary": "updated via POST",
        },
        headers=SERVICE_HEADERS,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["summary"] == "updated via POST"
    assert body["receipt_status"] == "present"


def test_put_update_still_works():
    reset_database()
    stored = _store()
    response = client.put(
        "/v1/memory/update",
        json={
            "user_token": USER_TOKEN,
            "session_token": stored["session_token"],
            "summary": "updated via PUT",
        },
        headers=SERVICE_HEADERS,
    )
    assert response.status_code == 200, response.text
    assert response.json()["summary"] == "updated via PUT"


def test_oversized_summary_422_does_not_echo_the_payload():
    reset_database()
    payload = "x" * 100_001
    response = client.post(
        "/v1/memory/store",
        json={"user_token": USER_TOKEN, "summary": payload},
        headers=SERVICE_HEADERS,
    )
    assert response.status_code == 422
    # The whole 100 KB input must not come back: body stays small, the
    # long run of x's is absent, and the truncation note names the size.
    assert len(response.text) < 5_000
    assert "x" * 500 not in response.text
    assert "[truncated, 100001 chars]" in response.text
    # Token redaction still applies alongside truncation.
    assert USER_TOKEN not in response.text


def test_short_values_are_not_truncated():
    reset_database()
    response = client.post(
        "/v1/memory/store",
        json={"user_token": USER_TOKEN, "summary": ""},
        headers=SERVICE_HEADERS,
    )
    assert response.status_code == 422
    errors = response.json()["detail"]
    summary_errors = [e for e in errors if e["loc"][-1] == "summary"]
    assert summary_errors, errors
    assert summary_errors[0]["input"] == ""
    assert "truncated" not in response.text
