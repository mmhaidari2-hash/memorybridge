#!/bin/sh
set -e

# Self-migrate at container start: apply the Alembic chain before
# serving. set -e makes a migration failure fail the container start
# (Railway's ON_FAILURE restart policy retries; a half-migrated
# schema must never serve traffic). The lifespan background schema
# repair in main.py remains as a safety net for drift, not a
# substitute for migrations.
echo "memorybridge: alembic upgrade head"
python -m alembic upgrade head

echo "memorybridge: starting uvicorn on 0.0.0.0:${PORT:-8000}"
exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}"
