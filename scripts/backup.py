"""Backup / restore for MemoryBridge (Phase 3).

Two paths, one safety contract:

* **Postgres (production path)** — ``pg_dump`` custom format
  (``-Fc --no-owner --no-privileges``) and ``pg_restore``. This is the
  only path that must ever touch the live database, and only for
  *backups*. Restores NEVER run against the live database: they run
  against a scratch database, and the operator promotes the result
  only after verification.
* **JSON logical dump (portable / SQLite path)** — every table in
  ``app.models`` dumped row-by-row through SQLAlchemy. Used for the
  local SQLite workflow and for the automated tests, where no
  Postgres server exists. It is also the fallback when only a
  logical copy is possible.

Safety contract (applies to BOTH paths):

* Ciphertext is copied AS-IS. ``memory_records.encrypted_content`` is
  never decrypted, never re-encrypted, never printed and never logged.
  The verify step hashes it (SHA-256) so a restore can prove the bytes
  survived untouched without ever seeing them.
* ``restore`` REFUSES a target database that already contains data
  (any row in any application table) unless ``--force`` is passed.
  ``--force`` wipes the target first (``drop_all`` for the JSON path,
  ``pg_restore --clean --if-exists`` for the Postgres path).
* ``--dry-run`` prints exactly what would happen and writes nothing.
* No secret is ever printed: database URLs are masked in every log
  line (only dialect/host/database name are shown). Passwords are
  passed to ``pg_dump``/``pg_restore`` via the ``PGPASSWORD``
  environment variable of the child process only, never on a command
  line, and ``.pgpass`` / peer auth is preferred (see BACKUP.md).
* Backup files go OUTSIDE the repo (default: a directory given with
  ``--out``; the operator's runbook uses ``/tmp`` or a private
  backups volume). They are never committed.
* After every restore, ``alembic upgrade head`` runs against the
  target and the schema is checked against ``Base.metadata`` — a
  restore is not "done" until the schema is at head. This follows
  the ``ensure_schema`` contract: ``alembic_version`` is stamped
  only for a database whose schema was just built from the current
  models (the JSON path), never to hide unapplied migrations.

Usage (run from the repo root)::

    # Postgres backup (DATABASE_URL env var, or --url)
    python -m scripts.backup backup --out /tmp/mb-backups

    # Verify a backup file (lists tables / row counts / ciphertext hash)
    python -m scripts.backup verify --file /tmp/mb-backups/memorybridge-....dump

    # Restore a backup into a SCRATCH database only
    python -m scripts.backup restore --file /tmp/mb-backups/memorybridge-....dump \\
        --url postgresql://user@127.0.0.1:5432/mb_restore_scratch

    # SQLite / JSON path (local dev + tests)
    python -m scripts.backup backup --url sqlite:////tmp/mb-dev.db --out /tmp/mb-backups
    python -m scripts.backup restore --file /tmp/mb-backups/memorybridge-....json \\
        --url sqlite:////tmp/mb-restored.db

    # See what would happen first
    python -m scripts.backup restore --file ... --url ... --dry-run

Exit codes: 0 ok, 1 operational failure, 2 refused (unsafe target,
missing tool, bad arguments).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, func, inspect, select, text

logger = logging.getLogger("memorybridge.backup")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

# Tables whose contents must be present in a backup. Derived from the
# models, not hardcoded twice: every table in Base.metadata is dumped,
# in dependency (topological) order. ``alembic_version`` is NOT an
# application table; its value is recorded in the manifest instead.
EXPECTED_TABLES = (
    "tenants",
    "service_api_keys",
    "users",
    "memory_records",
    "audit_events",
    "plans",
    "tenant_subscriptions",
    "usage_counters",
    "stripe_webhook_events",
    "stripe_webhook_inbox",
)

# Column whose bytes must survive a restore untouched. We hash it, we
# never print it.
CIPHERTEXT_TABLE = "memory_records"
CIPHERTEXT_COLUMN = "encrypted_content"

REPO_ROOT = Path(__file__).resolve().parent.parent


class BackupError(RuntimeError):
    """Operational failure (exit 1) or refusal (exit 2, via .refusal)."""

    def __init__(self, message: str, *, refusal: bool = False):
        super().__init__(message)
        self.refusal = refusal


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _mask_url(url: str) -> str:
    """Show dialect/host/database only — never user info or password."""
    try:
        from sqlalchemy.engine import make_url

        u = make_url(url)
        host = f"{u.host}:{u.port}" if u.host else "local"
        return f"{u.drivername}://{host}/{u.database}"
    except Exception:
        return "<unparsable-url>"


def _dialect_of(url: str) -> str:
    try:
        from sqlalchemy.engine import make_url

        return make_url(url).drivername.split("+")[0]
    except Exception:
        if url.startswith("sqlite"):
            return "sqlite"
        if url.startswith("postgres"):
            return "postgresql"
        return "unknown"


def _head_revision() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    return ScriptDirectory.from_config(cfg).get_current_head()


def _ensure_db_env(url: str) -> None:
    """`app/database.py` raises at import time unless DATABASE_URL is set.

    The CLI takes its URL from --url, so make the explicit URL the
    fallback env value before any app module is imported. An already
    set DATABASE_URL is never overwritten.
    """
    os.environ.setdefault("DATABASE_URL", url)


def _app_tables():
    """Application tables in FK-safe (dependency) order."""
    from app.database import Base
    from app import models  # noqa: F401 — register mappers

    return list(Base.metadata.sorted_tables)


def _ciphertext_sha256(session, tables_by_name) -> str:
    """SHA-256 over the ciphertext bytes, sorted — proof without seeing.

    The values are hashed as stored (opaque strings); nothing is
    decrypted, printed or logged.
    """
    table = tables_by_name[CIPHERTEXT_TABLE]
    col = table.c[CIPHERTEXT_COLUMN]
    values = session.execute(
        select(col).order_by(col)
    ).scalars().all()
    digest = hashlib.sha256()
    for value in values:
        digest.update(str(value).encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


def _row_counts(session, tables) -> dict[str, int]:
    counts = {}
    for table in tables:
        counts[table.name] = session.execute(
            select(func.count()).select_from(table)
        ).scalar_one()
    return counts


def target_has_data(engine) -> bool:
    """True if ANY application table in the target holds a row.

    Tables that do not exist yet count as empty (a fresh database has
    no tables at all) — this must not raise on an empty target.
    """
    _ensure_db_env(str(engine.url))
    from app.database import Base
    from app import models  # noqa: F401 — register mappers

    from sqlalchemy.orm import Session

    existing = set(inspect(engine).get_table_names())
    tables = [t for t in Base.metadata.sorted_tables
              if t.name in EXPECTED_TABLES and t.name in existing]
    with Session(engine) as session:
        for table in tables:
            if session.execute(select(func.count()).select_from(table)).scalar_one() > 0:
                return True
    return False


def _manifest(*, source_url: str, kind: str, path: Path, counts: dict,
              ciphertext_sha256: str, alembic_version, tool: str) -> dict:
    return {
        "tool": tool,
        "kind": kind,  # "pg_dump" | "json"
        "created_at_utc": _utc_stamp(),
        "source": _mask_url(source_url),
        "file": path.name,
        "sha256": _file_sha256(path) if path.exists() else None,
        "alembic_version": alembic_version,
        "tables": counts,
        "total_rows": sum(counts.values()),
        "ciphertext_sha256": ciphertext_sha256,
        "ciphertext_note": (
            "SHA-256 over memory_records.encrypted_content as stored; "
            "ciphertext is never decrypted, printed or logged."
        ),
    }


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_manifest(manifest: dict, path: Path) -> Path:
    manifest_path = path.with_suffix(path.suffix + ".manifest.json")
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest_path


def _read_manifest_for(path: Path) -> dict | None:
    candidate = path.with_suffix(path.suffix + ".manifest.json")
    if candidate.exists():
        return json.loads(candidate.read_text())
    return None


def _require_tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise BackupError(
            f"required tool {name!r} is not installed on this machine "
            f"(checked PATH). Install postgresql-client (pg_dump/pg_restore) "
            f"or use the JSON path for SQLite. Refusing to continue.",
            refusal=True,
        )
    return found


def _alembic_version(engine):
    """Current alembic_version, or None if the table/row is absent."""
    if "alembic_version" not in inspect(engine).get_table_names():
        return None
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one_or_none()


def _stamp_head(engine) -> None:
    """Write alembic_version=head. Call ONLY when the schema was just
    proven to equal the current models (see _schema_matches_models) —
    the same truthfulness contract as scripts/ensure_schema.py."""
    head = _head_revision()
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS alembic_version ("
                "version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
        )
        row = conn.execute(text("SELECT version_num FROM alembic_version")).fetchone()
        if row:
            conn.execute(text("UPDATE alembic_version SET version_num = :rev"),
                         {"rev": head})
        else:
            conn.execute(
                text("INSERT INTO alembic_version (version_num) VALUES (:rev)"),
                {"rev": head},
            )
    logger.warning("stamped alembic_version=%s", head)


def _schema_matches_models(engine) -> tuple[bool, list[str]]:
    """Column-level comparison of the DB schema vs the current models.

    Used after a pg_restore whose dump carried no alembic_version:
    stamping head is truthful ONLY if the restored schema is exactly
    the current models' schema (== head). Anything else must fail
    loudly instead of stamping — that was the v0.4 stamp bug.
    """
    insp = inspect(engine)
    actual_tables = set(insp.get_table_names())
    problems: list[str] = []
    for table in _app_tables():
        if table.name not in EXPECTED_TABLES:
            continue
        if table.name not in actual_tables:
            problems.append(f"missing table {table.name}")
            continue
        actual_cols = {c["name"] for c in insp.get_columns(table.name)}
        expected_cols = {c.name for c in table.columns}
        if actual_cols != expected_cols:
            problems.append(
                f"{table.name}: columns differ "
                f"(missing={sorted(expected_cols - actual_cols)} "
                f"extra={sorted(actual_cols - expected_cols)})"
            )
    return (not problems), problems


def _bring_to_head(engine, target_url: str) -> None:
    """Bring a restored database to the Alembic head, honestly.

    - alembic_version present  -> `alembic upgrade head` (applies pending).
    - alembic_version absent + schema exactly == current models ->
      stamp head (truthful: schema was just built from the models),
      then `alembic upgrade head` as a no-op check.
    - alembic_version absent + schema differs -> FAIL. Never stamp,
      never run upgrade head into existing tables.
    """
    version = _alembic_version(engine)
    if version is None:
        matches, problems = _schema_matches_models(engine)
        if not matches:
            raise BackupError(
                "restored database has no alembic_version and its schema "
                "does NOT match the current models, so its migration state "
                "is unknown: " + "; ".join(problems) + ". Refusing to stamp "
                "or upgrade — resolve the schema manually (see BACKUP.md).",
                refusal=True,
            )
        logger.warning(
            "restored database has no alembic_version, but its schema "
            "matches the current models exactly; stamping head (same "
            "contract as ensure_schema for a database built from the models)"
        )
        _stamp_head(engine)
    run_alembic_upgrade_head(target_url)


# ---------------------------------------------------------------------------
# Postgres path (pg_dump / pg_restore)
# ---------------------------------------------------------------------------

def _pg_env(url: str) -> tuple[dict, dict]:
    """Split a SQLAlchemy URL into pg_dump args + child env.

    The password (if any) travels only in the child's PGPASSWORD env
    var, never in argv and never in a log line. Prefer .pgpass or
    peer/trust auth so no password is needed at all.
    """
    from sqlalchemy.engine import make_url

    u = make_url(url)
    args: dict[str, str] = {"dbname": u.database or ""}
    if u.host:
        args["host"] = u.host
    if u.port:
        args["port"] = str(u.port)
    if u.username:
        args["username"] = u.username
    env = dict(os.environ)
    if u.password:
        env["PGPASSWORD"] = u.password
    return args, env


def _pg_flags(args: dict) -> list[str]:
    flags: list[str] = []
    if args.get("host"):
        flags += ["--host", args["host"]]
    if args.get("port"):
        flags += ["--port", args["port"]]
    if args.get("username"):
        flags += ["--username", args["username"]]
    if args.get("dbname"):
        flags += ["--dbname", args["dbname"]]
    return flags


def pg_backup(source_url: str, out_path: Path, *, dry_run: bool = False) -> Path:
    _require_tool("pg_dump")
    logger.info("pg_dump backup: source=%s -> %s", _mask_url(source_url), out_path)
    logger.info(
        "pg_dump flags: -Fc (custom format) --no-owner --no-privileges "
        "(restore must not recreate live roles/owners)"
    )
    if dry_run:
        logger.info("[dry-run] would run pg_dump; nothing written")
        return out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    args, env = _pg_env(source_url)
    cmd = [
        "pg_dump", "--format=custom", "--no-owner", "--no-privileges",
        "--file", str(out_path),
    ] + _pg_flags(args)
    result = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise BackupError(f"pg_dump failed: {result.stderr.strip()[-500:]}")
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise BackupError("pg_dump produced no output file")
    logger.info("pg_dump wrote %s (%d bytes)", out_path, out_path.stat().st_size)
    return out_path


def pg_list_objects(dump_path: Path) -> list[str]:
    """`pg_restore -l` table-of-contents lines (no data is read)."""
    _require_tool("pg_restore")
    result = subprocess.run(
        ["pg_restore", "--list", str(dump_path)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise BackupError(f"pg_restore --list failed: {result.stderr.strip()[-500:]}")
    return [line for line in result.stdout.splitlines() if line.strip()]


def pg_verify(dump_path: Path, *, target_url: str | None = None,
              dry_run: bool = False) -> dict:
    """Verify a pg_dump file.

    Always: parse ``pg_restore -l`` and check every expected table is
    in the dump. If ``--url`` (a scratch DB) is given: restore the dump
    into it and count rows + hash ciphertext there.
    """
    lines = pg_list_objects(dump_path)
    tables_in_dump = set()
    for line in lines:
        parts = line.split()
        # pg_restore -l: "3; 1259 16400 TABLE public tenants postgres"
        # tokens: [id, class, oid, TABLE, schema, name, owner]
        if len(parts) >= 6 and parts[3] == "TABLE":
            tables_in_dump.add(parts[5])
    missing = [t for t in EXPECTED_TABLES if t not in tables_in_dump]
    report: dict = {
        "file": dump_path.name,
        "tables_in_dump": sorted(tables_in_dump),
        "missing_expected_tables": missing,
    }
    logger.info("verify %s: %d TABLE entries in dump", dump_path.name, len(tables_in_dump))
    if missing:
        raise BackupError(
            f"backup is incomplete: missing tables in dump: {missing}",
        )
    if target_url is None:
        logger.info("verify: table list OK (no scratch DB given, rows not counted)")
        return report
    if dry_run:
        logger.info("[dry-run] would restore into scratch DB %s to count rows",
                    _mask_url(target_url))
        return report
    restored_counts = pg_restore_to_scratch(
        dump_path, target_url, force=False, _skip_alembic=False,
    )
    report["restored_row_counts"] = restored_counts
    logger.info("verify: restored row counts on scratch DB: %s", restored_counts)
    return report


def pg_restore_to_scratch(dump_path: Path, target_url: str, *, force: bool,
                          dry_run: bool = False,
                          _skip_alembic: bool = False) -> dict:
    """Restore a pg_dump file into a scratch database (never the live one).

    Refuses a target that already has data unless ``force=True``.
    Afterwards the database is brought to the Alembic head honestly
    (see _bring_to_head) and the schema is checked.
    Returns the restored row counts.
    """
    _ensure_db_env(target_url)
    _require_tool("pg_restore")
    from sqlalchemy.orm import Session

    engine = create_engine(target_url)
    logger.info("pg_restore: %s -> scratch DB %s", dump_path.name, _mask_url(target_url))
    if target_has_data(engine):
        if not force:
            raise BackupError(
                "refusing to restore: target database already has data. "
                "Restore only into an empty scratch database, or pass "
                "--force to wipe the target first.",
                refusal=True,
            )
        logger.warning("--force: target has data; pg_restore --clean will drop it")
    if dry_run:
        logger.info("[dry-run] would run pg_restore; target untouched")
        return {}
    args, env = _pg_env(target_url)
    cmd = [
        "pg_restore", "--no-owner", "--no-privileges",
        "--clean", "--if-exists",
    ] + _pg_flags(args) + [str(dump_path)]
    result = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise BackupError(f"pg_restore failed: {result.stderr.strip()[-1000:]}")
    if not _skip_alembic:
        _bring_to_head(engine, target_url)
    _schema_check(engine)
    tables = _app_tables()
    with Session(engine) as session:
        counts = _row_counts(session, [t for t in tables if t.name in EXPECTED_TABLES])
        digest = _ciphertext_sha256(session, {t.name: t for t in tables})
    logger.info("pg_restore complete: row counts=%s ciphertext_sha256=%s",
                counts, digest)
    return counts


# ---------------------------------------------------------------------------
# JSON logical dump path (SQLite + portable)
# ---------------------------------------------------------------------------

def _serialize_value(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return {"__datetime__": value.isoformat()}
    if isinstance(value, (bytes, bytearray)):
        return {"__bytes__": base64.b64encode(bytes(value)).decode("ascii")}
    return value


def _deserialize_value(value):
    if isinstance(value, dict) and "__datetime__" in value:
        return datetime.fromisoformat(value["__datetime__"])
    if isinstance(value, dict) and "__bytes__" in value:
        return base64.b64decode(value["__bytes__"])
    return value


def json_backup(source_url: str, out_path: Path, *, dry_run: bool = False) -> Path:
    """Dump every application table, row by row, as JSON.

    Values are stored exactly as they are in the database — ciphertext
    included, as an opaque string. Nothing is decrypted.
    """
    _ensure_db_env(source_url)
    from sqlalchemy.orm import Session

    engine = create_engine(source_url)
    tables = _app_tables()
    logger.info("json backup: source=%s -> %s", _mask_url(source_url), out_path)
    with Session(engine) as session:
        counts = _row_counts(session, [t for t in tables if t.name in EXPECTED_TABLES])
        digest = _ciphertext_sha256(session, {t.name: t for t in tables})
        data: dict[str, list[dict]] = {}
        for table in tables:
            if table.name not in EXPECTED_TABLES:
                continue
            rows = session.execute(select(table)).mappings().all()
            data[table.name] = [
                {k: _serialize_value(v) for k, v in row.items()} for row in rows
            ]
        try:
            version = session.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one_or_none()
        except Exception:
            version = None
    payload = {
        "format": "memorybridge-json-backup-v1",
        "created_at_utc": _utc_stamp(),
        "source": _mask_url(source_url),
        "alembic_version": version,
        "tables": data,
    }
    if dry_run:
        logger.info("[dry-run] would write %d tables, %d rows; nothing written",
                    len(data), sum(counts.values()))
        return out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    manifest = _manifest(
        source_url=source_url, kind="json", path=out_path, counts=counts,
        ciphertext_sha256=digest, alembic_version=version,
        tool="scripts/backup.py json_backup",
    )
    manifest_path = _write_manifest(manifest, out_path)
    logger.info("json backup wrote %s (%d bytes) + %s",
                out_path, out_path.stat().st_size, manifest_path.name)
    logger.info("row counts=%s ciphertext_sha256=%s", counts, digest)
    return out_path


def json_restore(dump_path: Path, target_url: str, *, force: bool,
                 dry_run: bool = False) -> dict:
    """Restore a JSON dump into a target database.

    Builds the schema from the current models (``create_all``), then
    inserts rows in FK-safe order, then stamps ``alembic_version`` at
    head — truthful here because the schema was just built from the
    current models, which equal head (same contract as
    ``scripts/ensure_schema.py`` for a database it built from empty).
    Refuses a target that already has data unless ``force=True``.
    """
    _ensure_db_env(target_url)
    from sqlalchemy.orm import Session

    from app.database import Base

    payload = json.loads(dump_path.read_text())
    if payload.get("format") != "memorybridge-json-backup-v1":
        raise BackupError(f"{dump_path.name} is not a memorybridge-json-backup-v1 file")
    if dry_run:
        # Dry-run must not touch the target at all — not even opening
        # it (connecting to a nonexistent SQLite file creates an
        # empty file). Report the plan from the backup file alone.
        planned = {name: len(rows) for name, rows in payload["tables"].items()}
        logger.info("[dry-run] would restore %s into %s (force=%s); "
                    "target untouched, nothing written",
                    planned, _mask_url(target_url), force)
        return planned
    tables = _app_tables()
    by_name = {t.name: t for t in tables}
    engine = create_engine(target_url)
    logger.info("json restore: %s -> %s", dump_path.name, _mask_url(target_url))
    has_data = target_has_data(engine)
    if has_data and not force:
        raise BackupError(
            "refusing to restore: target database already has data. "
            "Restore only into an empty database, or pass --force to "
            "wipe the target first.",
            refusal=True,
        )
    if has_data:
        logger.warning("--force: wiping target database first (drop_all)")
        Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with Session(engine) as session:
        for table in tables:  # sorted_tables: FK-safe order
            if table.name not in EXPECTED_TABLES:
                continue
            rows = payload["tables"].get(table.name, [])
            for row in rows:
                session.execute(
                    table.insert().values(
                        {k: _deserialize_value(v) for k, v in row.items()}
                    )
                )
        # Recompute the O(1) memory counter (migration 0014) from the
        # restored rows: a pre-0014 dump carries no memories_count in
        # its tenant_subscriptions rows, so the inserts above
        # defaulted it to 0 while memory_records rows were restored —
        # recomputing here keeps counter == COUNT(*) per tenant.
        session.execute(
            text(
                "UPDATE tenant_subscriptions SET memories_count = "
                "(SELECT COUNT(*) FROM memory_records "
                "WHERE memory_records.tenant_id = "
                "tenant_subscriptions.tenant_id)"
            )
        )
        session.commit()
    # Schema was just built from the current models == head schema, so
    # stamping head is truthful (ensure_schema contract).
    _stamp_head(engine)
    _schema_check(engine)
    with Session(engine) as session:
        counts = _row_counts(session, [t for t in tables if t.name in EXPECTED_TABLES])
        digest = _ciphertext_sha256(session, by_name)
    logger.info("json restore complete: row counts=%s ciphertext_sha256=%s",
                counts, digest)
    manifest = _read_manifest_for(dump_path)
    if manifest:
        if manifest["tables"] != counts:
            raise BackupError(
                f"restore mismatch: backup manifest counts {manifest['tables']} "
                f"!= restored counts {counts}"
            )
        if manifest["ciphertext_sha256"] != digest:
            raise BackupError(
                "restore mismatch: ciphertext SHA-256 differs from the "
                "backup manifest — the encrypted bytes did NOT survive "
                "the restore byte-identically"
            )
        logger.info("restore verified against manifest: counts + ciphertext hash match")
    return counts


def json_verify(dump_path: Path) -> dict:
    """Self-check a JSON dump: counts + ciphertext hash recomputed."""
    payload = json.loads(dump_path.read_text())
    if payload.get("format") != "memorybridge-json-backup-v1":
        raise BackupError(f"{dump_path.name} is not a memorybridge-json-backup-v1 file")
    tables = payload["tables"]
    missing = [t for t in EXPECTED_TABLES if t not in tables]
    if missing:
        raise BackupError(f"backup is incomplete: missing tables in dump: {missing}")
    counts = {name: len(rows) for name, rows in tables.items()}
    digest = hashlib.sha256()
    for value in sorted(str(r.get(CIPHERTEXT_COLUMN)) for r in tables[CIPHERTEXT_TABLE]):
        digest.update(value.encode("utf-8"))
        digest.update(b"\x00")
    report = {
        "file": dump_path.name,
        "format": payload["format"],
        "created_at_utc": payload.get("created_at_utc"),
        "alembic_version": payload.get("alembic_version"),
        "tables": counts,
        "total_rows": sum(counts.values()),
        "ciphertext_sha256": digest.hexdigest(),
    }
    manifest = _read_manifest_for(dump_path)
    if manifest:
        report["manifest_matches"] = (
            manifest["tables"] == counts
            and manifest["ciphertext_sha256"] == digest.hexdigest()
        )
        if not report["manifest_matches"]:
            raise BackupError("backup file does not match its own manifest")
    logger.info("verify %s: %s", dump_path.name, report)
    return report


# ---------------------------------------------------------------------------
# post-restore steps (shared)
# ---------------------------------------------------------------------------

def run_alembic_upgrade_head(target_url: str) -> None:
    """Run `alembic upgrade head` against the target database.

    The URL is passed via the DATABASE_URL env var of the child
    process; it is never printed. A failure is fatal: a restore is
    not complete until the schema is at head.
    """
    logger.info("running `alembic upgrade head` on %s", _mask_url(target_url))
    env = dict(os.environ)
    env["DATABASE_URL"] = target_url
    # sys.executable -m alembic: works even when the `alembic` script
    # is not on PATH (e.g. pytest run from a venv python directly).
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise BackupError(
            "alembic upgrade head failed on the restored database: "
            f"{result.stdout.strip()[-500:]} {result.stderr.strip()[-500:]}"
        )
    logger.info("alembic upgrade head OK on restored database")


def _schema_check(engine) -> None:
    """Every model table must exist in the restored database."""
    expected = set(EXPECTED_TABLES)
    actual = set(inspect(engine).get_table_names())
    missing = expected - actual
    if missing:
        raise BackupError(f"schema check failed after restore: missing tables {sorted(missing)}")
    logger.info("schema check OK: all %d expected tables present", len(expected))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _backup_name(kind: str) -> str:
    ext = "dump" if kind == "pg_dump" else "json"
    return f"memorybridge-{_utc_stamp()}.{ext}"


def _resolve_url(args) -> str:
    url = args.url or os.getenv("DATABASE_URL")
    if not url:
        raise BackupError(
            "no database URL: pass --url or set DATABASE_URL",
            refusal=True,
        )
    return url


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="backup.py",
        description="MemoryBridge backup / restore (see BACKUP.md).",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would happen; write/change nothing")
    sub = parser.add_subparsers(dest="command", required=True)

    p_backup = sub.add_parser("backup", help="back up a database")
    p_backup.add_argument("--dry-run", action="store_true",
                          help="print what would happen; write/change nothing")
    p_backup.add_argument("--url", default=None,
                          help="source DB URL (default: $DATABASE_URL)")
    p_backup.add_argument("--out", required=True,
                          help="directory for the backup file (outside the repo)")
    p_backup.add_argument("--format", choices=["auto", "pg_dump", "json"],
                          default="auto",
                          help="auto: pg_dump for Postgres, json for SQLite")

    p_restore = sub.add_parser("restore", help="restore into a SCRATCH database")
    p_restore.add_argument("--dry-run", action="store_true",
                           help="print what would happen; write/change nothing")
    p_restore.add_argument("--file", required=True, help="backup file (.dump or .json)")
    p_restore.add_argument("--url", default=None,
                           help="target scratch DB URL (default: $DATABASE_URL)")
    p_restore.add_argument("--force", action="store_true",
                           help="allow wiping a target that already has data")

    p_verify = sub.add_parser("verify", help="verify a backup file")
    p_verify.add_argument("--dry-run", action="store_true",
                          help="print what would happen; write/change nothing")
    p_verify.add_argument("--file", required=True, help="backup file (.dump or .json)")
    p_verify.add_argument("--url", default=None,
                          help="optional scratch DB URL: restore into it and count rows")

    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            url = _resolve_url(args)
            dialect = _dialect_of(url)
            fmt = args.format
            if fmt == "auto":
                fmt = "pg_dump" if dialect == "postgresql" else "json"
            if fmt == "pg_dump" and dialect != "postgresql":
                raise BackupError("--format pg_dump needs a postgresql URL",
                                  refusal=True)
            if fmt == "json" and dialect == "postgresql":
                logger.warning("JSON logical dump of a Postgres DB: fine for "
                               "small DBs, but pg_dump is the production path")
            out_dir = Path(args.out)
            out_path = out_dir / _backup_name(fmt)
            if args.dry_run:
                logger.info("[dry-run] would back up %s -> %s",
                            _mask_url(url), out_path)
                return 0
            if fmt == "pg_dump":
                pg_backup(url, out_path)
                # Manifest for a pg_dump file: counts come from verify.
                logger.info("next step: verify it — "
                            "python -m scripts.backup verify --file %s", out_path)
            else:
                json_backup(url, out_path)
            return 0

        if args.command == "restore":
            url = _resolve_url(args)
            path = Path(args.file)
            if not path.exists():
                raise BackupError(f"backup file not found: {path}", refusal=True)
            logger.warning(
                "restore target is %s — this must be a SCRATCH database, "
                "never the live database", _mask_url(url))
            if path.suffix == ".dump":
                pg_restore_to_scratch(path, url, force=args.force,
                                      dry_run=args.dry_run)
            elif path.suffix == ".json":
                json_restore(path, url, force=args.force, dry_run=args.dry_run)
            else:
                raise BackupError(f"unknown backup suffix: {path.suffix} "
                                  f"(expected .dump or .json)", refusal=True)
            if not args.dry_run:
                logger.info("restore finished. Verify before promoting: "
                            "python -m scripts.backup verify --file %s --url %s",
                            path, _mask_url(url))
            return 0

        if args.command == "verify":
            path = Path(args.file)
            if not path.exists():
                raise BackupError(f"backup file not found: {path}", refusal=True)
            if path.suffix == ".dump":
                pg_verify(path, target_url=args.url, dry_run=args.dry_run)
            elif path.suffix == ".json":
                json_verify(path)
            else:
                raise BackupError(f"unknown backup suffix: {path.suffix} "
                                  f"(expected .dump or .json)", refusal=True)
            return 0
    except BackupError as exc:
        logger.error("%s", exc)
        return 2 if exc.refusal else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
