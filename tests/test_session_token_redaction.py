"""M1: 422 responses must not echo ``session_token`` (or ``user_token``).

Pydantic puts the submitted value in each error's ``input`` — a field
error on the token itself, or a sibling-field error carrying the whole
body. Both cases must show ``"[redacted]"`` for either token field.
"""

import os

SERVICE_API_KEY = "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz"
ADMIN_API_KEY = "mba_test_admin_key_abcdefghijklmnopqrstuvwxyz012345"
SERVICE_HEADERS = {"X-MemoryBridge-Key": SERVICE_API_KEY}

os.environ.setdefault("SERVICE_API_KEYS", SERVICE_API_KEY)
os.environ.setdefault("ADMIN_API_KEY", ADMIN_API_KEY)

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.billing import ensure_plans
from app.config import clear_settings_cache
from app.database import Base, get_db, set_session_factory
from app.rate_limit import rate_limiter
from app.validation_errors import _REDACTED, redact_validation_errors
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


def reset_database():
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    rate_limiter.reset()
    with TestingSessionLocal() as db:
        ensure_plans(db)


USER_TOKEN = "utok_" + "a" * 27  # 32 chars, passes min_length=16
SESSION_TOKEN = "stok_" + "b" * 27  # 32 chars, passes min_length=16
SHORT_SESSION_TOKEN = "tok-abc123"  # 10 chars, fails min_length=16


def test_short_session_token_is_redacted_in_422():
    reset_database()
    response = client.post(
        "/v1/memory/store",
        json={
            "user_token": USER_TOKEN,
            "session_token": SHORT_SESSION_TOKEN,
            "summary": "hello",
        },
        headers=SERVICE_HEADERS,
    )
    assert response.status_code == 422
    assert SHORT_SESSION_TOKEN not in response.text
    assert USER_TOKEN not in response.text
    errors = response.json()["detail"]
    session_errors = [e for e in errors if e["loc"][-1] == "session_token"]
    assert session_errors, errors
    assert all(e["input"] == _REDACTED for e in session_errors)


def test_full_body_422_redacts_both_tokens():
    reset_database()
    # Missing required ``summary``: the error's ``input`` is the whole
    # submitted body, so both tokens must be redacted inside it.
    response = client.post(
        "/v1/memory/store",
        json={"user_token": USER_TOKEN, "session_token": SESSION_TOKEN},
        headers=SERVICE_HEADERS,
    )
    assert response.status_code == 422
    assert USER_TOKEN not in response.text
    assert SESSION_TOKEN not in response.text
    errors = response.json()["detail"]
    summary_errors = [e for e in errors if e["loc"][-1] == "summary"]
    assert summary_errors, errors
    body_input = summary_errors[0]["input"]
    assert body_input["user_token"] == _REDACTED
    assert body_input["session_token"] == _REDACTED


def test_redact_validation_errors_unit():
    errors = redact_validation_errors(
        [
            {
                "type": "string_too_short",
                "loc": ("body", "session_token"),
                "msg": "String should have at least 16 characters",
                "input": SHORT_SESSION_TOKEN,
            },
            {
                "type": "missing",
                "loc": ("body", "summary"),
                "msg": "Field required",
                "input": {"user_token": USER_TOKEN, "session_token": SESSION_TOKEN},
            },
            {
                "type": "string_too_short",
                "loc": ("body", "user_token"),
                "msg": "String should have at least 16 characters",
                "input": "short-user-token",
            },
        ]
    )
    assert errors[0]["input"] == _REDACTED
    assert errors[1]["input"] == {
        "user_token": _REDACTED,
        "session_token": _REDACTED,
    }
    assert errors[2]["input"] == _REDACTED
