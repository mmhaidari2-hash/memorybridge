# AGENTS.md — MemoryBridge

Read this before changing anything in this repo. MemoryBridge is a
self-hosted, multi-tenant persistence service for encrypted AI
application memory (FastAPI + PostgreSQL + Alembic, React/Vite site in
`web/`). Current version: v0.4 Commercial Foundation.

## Layout

- `main.py` — FastAPI app, `/health`, `/ready`, `/metrics`, serves `web/dist`
- `app/` — config, security (AES-256-GCM + AAD), models, billing, audit, rate limiting
- `routers/` — `/v1` application + admin + billing routes
- `migrations/versions/` — Alembic chain, head is `0008_stripe_webhook_inbox`
- `scripts/ensure_schema.py` — drift repair (see Schema rule below)
- `scripts/dev_up.sh` / `scripts/dev_up.ps1` — one-command local bring-up (SQLite)
- `tests/` — pytest suite (SQLite in-memory via `tests/conftest.py`)
- `web/` — marketing site + signup UI (React 19 + Vite 8, no web tests yet)

## Commands

```bash
PYTHONPATH=. pytest -q            # full test suite (must stay green)
alembic upgrade head               # apply migrations (fresh DB only via docker-compose)
./scripts/dev_up.sh                # local laptop bring-up (Mac/Linux)
powershell -ExecutionPolicy Bypass -File .\scripts\dev_up.ps1   # Windows
cd web && npm install && npm run build   # build the site into web/dist
```

## Rules

1. **Alembic owns schema state.** `scripts/ensure_schema.py::repair()`
   heals missing tables/columns only. It stamps `alembic_version`
   ONLY for a database it built from empty; it NEVER stamps a database
   that already had tables — stamping a drifted DB hides unapplied
   migrations (notably the 0004 audit FK change). Never reintroduce an
   unconditional stamp. After repair on a drifted DB, run
   `alembic upgrade head` and verify.
2. **Never delete or weaken a test to make the suite green.** Add a
   regression test with every bug fix.
3. **No secrets in the repo.** Keys live in env vars only (see
   `.env.example`). Never commit `.env`, `*.db`, or `web/dist`.
4. **Prices are fixed by the owner** (Free $0 / Starter $49 / Growth
   $199). Do not change them without the owner.
5. **Selective merges only.** Do not merge binary ZIP snapshots
   (`exports/*.zip`) or MENTOR placeholder files
   (`docs/mentor-requests/*.md` — they say "Remove it before merging").
   Bring in only code/fixes that belong to MemoryBridge v0.4.
6. **No production-ready claims** without a green full test run plus a
   verified schema check against the real database.

## Known gaps (do not claim these are done)

- Backup/restore procedure exists (`scripts/backup.py` + `BACKUP.md`,
  Phase 3): pg_dump/pg_restore for Postgres, JSON logical dump for
  SQLite/dev. Restore only ever targets a scratch DB and refuses a
  target with data unless `--force`; `alembic upgrade head` + schema
  check run after every restore. Postgres path proven on a scratch
  PostgreSQL 16 server in-VM (see BACKUP.md §5 + REPORT.md); a
  backup from the *live* Railway DB is still untested — run the
  staging drill first. No `unsuspend` endpoint for
  suspended tenants; API/admin keys use plain SHA-256 (no pepper —
  changing this invalidates existing keys, owner decision needed);
  audit "append-only" is a code convention, not a DB-enforced rule;
  `web/dist` is built by CI and the Dockerfile (Phase 3, merged
  PR #13; a real deploy check is still pending):
  `.github/workflows/ci.yml` has a `web` job (Node 22, `npm ci`,
  `npm run build`, verifies `web/dist`) and the `Dockerfile` has a
  `node:22-slim` build stage copying `web/dist` into the Python image.
