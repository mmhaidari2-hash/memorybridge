# syntax=docker/dockerfile:1

# ---- Stage 1: build the marketing site (React 19 + Vite 8) ----
# Produces web/dist, which main.py serves (WEB_DIST = <repo>/web/dist).
# Kept separate from the Python image so the runtime stays slim and the
# Node toolchain never ships to production. Node 22 LTS satisfies Vite 8
# (>=22.12). Uses `npm ci` (lockfile-pinned) so the build is reproducible.
FROM node:22-slim AS web-build

WORKDIR /web

COPY web/package.json web/package-lock.json ./
RUN npm ci

COPY web/ ./
RUN npm run build

# ---- Stage 2: Python runtime ----
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN addgroup --system memorybridge \
    && adduser --system --ingroup memorybridge memorybridge

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=memorybridge:memorybridge . .
# Bring in the freshly built site AFTER the source copy, so a stale local
# web/dist (if one ever reaches the build context) can never shadow it.
# (.dockerignore already excludes web/dist and web/node_modules.)
COPY --from=web-build --chown=memorybridge:memorybridge /web/dist ./web/dist
RUN chmod +x /app/scripts/docker-entrypoint.sh

USER memorybridge

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=5 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT','8000'), timeout=3)" || exit 1

# Self-migrate at container start: the entrypoint runs
# `python -m alembic upgrade head` (fail-fast under set -e) and then
# execs uvicorn with the same host/port args as before. Rollback is
# reverting this change or overriding the start command; the lifespan
# background schema repair remains as a safety net.
ENTRYPOINT ["sh", "scripts/docker-entrypoint.sh"]
