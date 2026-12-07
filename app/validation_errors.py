"""Redact ``user_token`` and ``session_token`` values from 422
validation-error bodies.

Round-1 Low, carried over: FastAPI's default ``RequestValidationError``
handler returns ``exc.errors()`` verbatim, and Pydantic includes the
submitted value in each error's ``input`` — so a 422 echoed the full
``user_token`` back in two ways:

1. a field error on ``user_token`` itself (e.g. too short) carries the
   token as that error's ``input``;
2. an error on a *sibling* field (e.g. missing ``summary``) carries the
   whole submitted body, token included, as its ``input`` dict.

The same echo applied to ``session_token`` values, so both token
fields are redacted here. This module registers a handler that strips
those values from the error payload before it is sent. It only touches
the error body — never the request — and it keeps the 422 status and
the rest of the error shape (``loc`` / ``type`` / ``msg`` / ``ctx``)
intact, so clients can still tell which field failed and why.

Long submitted values are also truncated: a 422 for an oversized
``summary`` (100,001 chars) used to echo the entire payload back
(~100 KB error body, found by the 7 Dec 2026 company simulation).
String values in error payloads are now capped at a short preview
with the original length noted; token redaction still runs first and
is unaffected.

Registration (in ``main.py`` — this module deliberately does NOT
import the app, so the handler is wired explicitly at startup)::

    from app.validation_errors import register_validation_error_handler
    register_validation_error_handler(app)
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

_REDACTED = "[redacted]"

# Field names whose submitted values must never appear in an error body.
_SENSITIVE_FIELDS = frozenset({"user_token", "session_token"})

# Longest string preview kept in an error body; longer values are cut
# to this many characters plus a length note (a 100 KB summary must not
# come back as a 100 KB 422 body).
_MAX_PREVIEW_CHARS = 80


def _truncate_value(value: Any) -> Any:
    """Recursively cap long strings at a short preview with length."""
    if isinstance(value, str):
        if len(value) > _MAX_PREVIEW_CHARS:
            return f"{value[:_MAX_PREVIEW_CHARS]}…[truncated, {len(value)} chars]"
        return value
    if isinstance(value, dict):
        return {key: _truncate_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_truncate_value(item) for item in value]
    return value


def _redact_value(value: Any) -> Any:
    """Recursively replace values stored under a sensitive field name."""
    if isinstance(value, dict):
        return {
            key: (_REDACTED if key in _SENSITIVE_FIELDS else _redact_value(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value]
    return value


def redact_validation_errors(errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of Pydantic's ``exc.errors()`` with ``user_token``
    and ``session_token`` values stripped.

    Two cases: an error whose ``loc`` ends in a sensitive field has the
    token itself as ``input`` (redact the whole input); any other error
    may carry a token nested inside its ``input``/``ctx`` (redact
    recursively by field name).
    """
    redacted: list[dict[str, Any]] = []
    for error in errors:
        error = deepcopy(error)
        loc = error.get("loc", ())
        if loc and loc[-1] in _SENSITIVE_FIELDS:
            error["input"] = _REDACTED
        else:
            if "input" in error:
                error["input"] = _truncate_value(_redact_value(error["input"]))
            if "ctx" in error:
                error["ctx"] = _truncate_value(_redact_value(error["ctx"]))
        redacted.append(error)
    return redacted


async def validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": redact_validation_errors(jsonable_encoder(exc.errors()))},
    )


def register_validation_error_handler(app: FastAPI) -> FastAPI:
    """Register the redacting ``RequestValidationError`` handler on ``app``.

    Returns the app, so it can be called inline at startup. Safe to call
    once; registering twice replaces the handler with an identical one.
    """
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    return app
