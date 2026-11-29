# MemoryBridge — Backup & Restore (Phase 3)

> **Status:** implemented in `scripts/backup.py` + `tests/test_backup_restore.py`.
> The SQLite/JSON path is tested end-to-end in this repo (see «Test
> evidence» below). **The real Postgres `pg_dump`/`pg_restore` path
> has NOT yet been run against a live Postgres server in this
> session** — it is code-reviewed and unit-tested for its command
> construction, with an opt-in test, but the operator must run the
> first real Postgres drill ( §5 ) before trusting it with the live
> database. Nothing here ever touches the live Railway database.

## 1. What is backed up

Every application table, in dependency order (from `app/models.py`):

`tenants`, `service_api_keys`, `users`, `memory_records`,
`audit_events`, `plans`, `tenant_subscriptions`, `usage_counters`,
`stripe_webhook_events`, `stripe_webhook_inbox`.

`alembic_version` is **not** an application table: its value is
recorded in the backup manifest, and after a restore the schema is
brought to head with `alembic upgrade head` (see §3).

### Ciphertext rule — read this first

`memory_records.encrypted_content` is copied **as-is**. It is never
decrypted, never re-encrypted, never printed and never logged. The
backup manifest and the verify step carry only a **SHA-256 hash** of
the stored ciphertext values, so a restore can prove the encrypted
bytes survived byte-identically without anyone ever seeing them.
The encryption keys are **not** part of any backup: a backup without
its `ENCRYPTION_KEY` / `ENCRYPTION_KEYS` is unreadable by design.
**Store the keys separately from the backups** (Railway variables /
secret manager), and test restores with the keys available.

## 2. The two paths

| | Postgres — production path | JSON — portable / SQLite path |
|---|---|---|
| Command | `python -m scripts.backup backup --out DIR` with a `postgresql://` URL (auto) | same command with a `sqlite://` URL (auto), or `--format json` |
| Format | `pg_dump -Fc --no-owner --no-privileges` → `memorybridge-<UTC>.dump` | logical JSON dump → `memorybridge-<UTC>.json` |
| Manifest | created by `verify` (row counts come from a scratch restore) | `<file>.manifest.json` written next to the backup: row counts, `alembic_version`, ciphertext SHA-256, file SHA-256 |
| Restore | `pg_restore --no-owner --no-privileges --clean --if-exists` into a scratch DB | `create_all` from current models + row insert in FK order |
| Use | live DB backups, disaster recovery | local dev, CI/tests, small DBs, portability |

`--no-owner --no-privileges` matters: a dump taken from Railway
must not try to recreate Railway roles/owners when restored
elsewhere. Restore therefore never needs (and never gets) the live
roles.

## 3. Commands

Run from the repo root. The database URL comes from `--url` or from
`$DATABASE_URL`; it is **masked in every log line** (dialect/host/db
only — never credentials). Backups go to a directory **outside the
repo** (`/tmp` in the examples, a private backups volume in
production). They are never committed.

```bash
# 1. Back up (Postgres example — the live DB is only ever READ here)
python -m scripts.backup backup --out /tmp/mb-backups

# 2. Verify the file: lists tables, and fails if any expected table is missing
python -m scripts.backup verify --file /tmp/mb-backups/memorybridge-20261128T120000Z.dump

#    Stronger verify: restore into a scratch DB and count rows there
python -m scripts.backup verify --file /tmp/mb-backups/memorybridge-....dump \
    --url postgresql://backupcheck@127.0.0.1:5432/mb_verify_scratch

# 3. Dry-run first — prints the plan, writes nothing
python -m scripts.backup restore --file /tmp/mb-backups/memorybridge-....dump \
    --url postgresql://.../mb_restore_scratch --dry-run

# 4. Restore into a SCRATCH database (never the live one)
python -m scripts.backup restore --file /tmp/mb-backups/memorybridge-....dump \
    --url postgresql://.../mb_restore_scratch
```

After every restore the tool runs, in order:

1. **Refusal guard** — if the target already has any row in any
   application table, restore stops (exit 2) unless `--force` is
   passed. `--force` wipes the target first.
2. **Restore** (`pg_restore` / JSON insert).
3. **`alembic upgrade head`** against the target — a restore is not
   complete until the schema is at head. This follows the
   `ensure_schema` contract: `alembic_version` is stamped only when
   the schema was just built from the current models (the JSON
   path, where `create_all` builds it), never to hide unapplied
   migrations.
4. **Schema check** — all 10 expected tables must exist.
5. **Manifest check** (JSON path) — restored row counts and the
   ciphertext SHA-256 must equal the backup manifest, otherwise the
   restore fails loudly.

Exit codes: `0` ok · `1` operational failure · `2` refused
(unsafe target, missing tool, bad arguments, missing file).

## 4. Operator runbook — live database

**Backups (safe, read-only):**

1. Set `DATABASE_URL` to the Railway Postgres URL (from Railway
   variables; never paste it into chat, tickets or the repo).
   Prefer `.pgpass` / peer auth so no password is in the environment.
2. `python -m scripts.backup backup --out /private/backups/dir`
3. `python -m scripts.backup verify --file <the .dump file>`
4. Keep the `.dump` **and** the keys separately. Recommended:
   daily `pg_dump`, keep 7 daily + 4 weekly copies, off-site.

**Restore drill (do this on staging BEFORE you ever need it for real):**

1. Create an **empty scratch database** (new Railway Postgres, or
   local `createdb mb_restore_scratch`). It must not be the live DB.
2. `python -m scripts.backup restore --file <backup> --url <scratch URL>`
   (add `--dry-run` first if you want to see the plan).
3. Check the printed row counts + ciphertext SHA-256 against the
   backup manifest.
4. Point a staging API at the scratch DB and smoke-test: login,
   store/recall one memory, check audit rows exist.
5. **Only then** decide about promotion to live — that step is a
   human decision, not part of this tool. The tool deliberately has
   no "restore over live" mode.

**If a restore is refused:** the target already has data. Either
use a fresh empty scratch DB, or pass `--force` (which wipes the
target — only ever on a scratch DB).

## 5. Test evidence — what was actually run

Run in this VM on 2026-11-28 (full detail in `REPORT.md`):

- **SQLite/JSON path — tested end-to-end, green.** Full suite:
  `63 passed, 2 skipped` (57 pre-existing + 6 new backup tests).
  The roundtrip test seeds 1 tenant + 1 user + 1 service key +
  2 encrypted memories + 1 audit event + 1 plan + 1 subscription +
  1 usage counter + 2 Stripe rows (**11 rows, 10 tables**), backs
  up, wipes the DB file, restores, and asserts identical row counts
  and byte-identical ciphertext (SHA-256
  `fdbf1779…c17c2a7`, matching the manifest). Also tested:
  refusal without `--force` (exit 2), `--force` wipe-and-restore,
  dry-run writing nothing, verify recomputing counts/hash, and
  verify rejecting a tampered backup.
- **Postgres path — tested end-to-end on a real server in this
  session.** PostgreSQL 16.15 was installed in the VM
  (`apt-get install postgresql-16`, cluster `16/main` on port
  5432) and the opt-in tests ran against scratch databases only
  (`mb_backup_test`, `mb_verify_scratch` — never the live DB):
  `2 passed` (`test_pg_dump_restore_roundtrip_on_scratch_postgres`,
  `test_postgres_restore_refuses_target_with_data`). The roundtrip
  test seeds 1 tenant + 1 user + 1 encrypted memory + 1 audit
  event, runs `pg_dump -Fc`, verifies the table list with
  `pg_restore -l`, wipes the scratch DB, restores, runs
  `alembic upgrade head`, and asserts row counts + byte-identical
  ciphertext + `alembic_version = 0008_stripe_webhook_inbox`.
  A CLI-level drill confirmed the same: `pg_dump` wrote a
  24,996-byte `.dump`; `verify --url <scratch>` restored it with
  counts `{tenants: 1, users: 1, memory_records: 1, audit_events: 1}`
  and the ciphertext came back byte-identical.
  Two real bugs were found and fixed by this Postgres run (see
  `REPORT.md`): an off-by-one in the `pg_restore -l` parser, and
  the missing-`alembic_version` case after restore.
  **Still NOT tested:** a backup taken from the *live Railway*
  database, and a restore of a dump whose source had a drifted
  schema — the operator must run the §4 drill on staging first.
  The opt-in tests stay opt-in (skipped unless `MB_TEST_PG_URL`
  points at a scratch Postgres DB *and* `pg_dump`/`pg_restore`
  are installed). Run them with:
  ```bash
  MB_TEST_PG_URL=postgresql://postgres@127.0.0.1:5432/mb_backup_test \
      pytest tests/test_backup_restore.py -k postgres -v
  ```
  (scratch DB must exist and be empty; the test drops/recreates
  its tables and never touches any other database).

## 6. Known limits

- The JSON path loads the whole dump into memory — fine for local
  dev and tests, not for a multi-GB production DB. Production
  backups must use `pg_dump`.
- `pg_dump` needs network/credential access to the live DB and the
  `postgresql-client` package on the operator machine; the tool
  refuses (exit 2) with a clear message if it is missing.
- A backup restores **data**, not the live service: after a real
  disaster the operator still has to redeploy the API, re-point
  `DATABASE_URL`, and re-check the Railway schema (notably the
  0004 audit FK — see the consolidation report).
- Stripe webhook inbox rows are backed up, but re-delivering old
  webhooks after a restore is a separate operational decision
  (idempotency keys in `stripe_webhook_events` prevent double
  processing).
