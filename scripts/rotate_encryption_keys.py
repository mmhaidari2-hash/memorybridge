"""Re-encrypt memory_records to per-tenant HKDF DEKs (PR-E).

Batch-rotates every ``memory_records`` row whose stored
``key_version`` differs from the target version (default: the active
HKDF version, ``100 + ENCRYPTION_ACTIVE_VERSION``). Each row is
decrypted under its stored version — legacy master-key rows and older
HKDF rows alike — and re-encrypted under the target version's
per-tenant DEK with a fresh nonce. Only ``encrypted_content`` and
``key_version`` change: receipts hash plaintext summaries, so receipt
verification is unaffected, and ``updated_at`` is preserved so list
ordering does not shift under the operator.

Safety contract:

* **Idempotent** — re-running after a complete rotation migrates
  0 rows.
* **Batched + resumable** — rows are processed in batches
  (``--batch-size``, default 200) with a commit per batch. Interrupt
  at any point and re-run: committed batches stay migrated, the rest
  are picked up again. Rows are never left half-updated (ciphertext
  and key_version change in one UPDATE).
* **Concurrent-write safe** — each UPDATE is guarded on the exact
  ciphertext + key_version that was decrypted. If the API updated the
  row in between, the guard matches 0 rows, the row is counted as
  ``skipped_concurrent`` and left for the next run — a rotation can
  never overwrite a newer memory with a stale plaintext.
* **Failures are reported, never dropped** — a row that fails
  decryption (corrupt ciphertext, unknown key version) keeps its
  bytes untouched, is listed by record id with the error type, and
  the run exits 1 so automation notices. It is retried on the next
  run.
* **No secrets out** — plaintext, ciphertext and key material are
  never printed or logged. Output is counts plus failed record ids.
* **Old masters must stay configured** — decryption of not-yet-rotated
  rows needs their master versions in ``ENCRYPTION_KEYS``. Keep every
  old master version configured until a rotation run reports
  ``failed=0`` with every row at the target; only then may a master
  version be retired (and only after a backup).

Configuration is read exactly like the app (``app.config.get_settings``):
``DATABASE_URL`` plus ``ENCRYPTION_KEY`` / ``ENCRYPTION_KEYS`` /
``ENCRYPTION_ACTIVE_VERSION`` (and the other app env vars) must be set
as they are for the running service.

Usage (run from the repo root, with the service env loaded)::

    # Preview: counts only, writes nothing (still test-decrypts, so
    # would-fail rows are reported before you commit to a real run)
    python -m scripts.rotate_encryption_keys --dry-run

    # Rotate to the active HKDF version
    python -m scripts.rotate_encryption_keys

    # Rotate to a specific HKDF version, smaller batches
    python -m scripts.rotate_encryption_keys --target-version 102 --batch-size 50

Exit codes: 0 = every row at target, 1 = incomplete (decryption
failures or concurrent skips remain — fix/re-run), 2 = refused
(bad target, missing configuration).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

logger = logging.getLogger("memorybridge.rotate_encryption_keys")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

DEFAULT_BATCH_SIZE = 200


@dataclass
class RotationReport:
    """Outcome of one rotation run. Counts only — never content."""

    target_version: int
    dry_run: bool
    total_rows: int = 0
    already_at_target: int = 0
    # Rows re-encrypted (or, in dry-run, rows that WOULD re-encrypt).
    migrated: int = 0
    failed: int = 0
    skipped_concurrent: int = 0
    # (record_id, exception type name) per failed row, in id order.
    failures: List[Tuple[str, str]] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return self.failed == 0 and self.skipped_concurrent == 0


def _resolve_target(target_version: Optional[int]) -> int:
    """Validate the target version against the configured keyring.

    The target must be an HKDF version (>= 100) whose master version
    is configured. Rotating TO a legacy master-key version is refused:
    rotation exists to move rows onto per-tenant DEKs.
    """
    from app.config import HKDF_OFFSET, get_settings
    from app.security import active_key_version

    target = active_key_version() if target_version is None else target_version
    if target < HKDF_OFFSET:
        raise ValueError(
            f"target version {target} is not an HKDF version "
            f"(must be >= {HKDF_OFFSET}); refusing to rotate rows "
            "back to a shared master key"
        )
    master_version = target - HKDF_OFFSET
    if master_version < 1 or master_version not in get_settings().keyring.keys:
        raise ValueError(
            f"target version {target} needs master version "
            f"{master_version}, which is not in ENCRYPTION_KEYS"
        )
    return target


def rotate(
    session_factory: Callable,
    *,
    target_version: Optional[int] = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    dry_run: bool = False,
) -> RotationReport:
    """Rotate all off-target memory_records rows to the target version.

    ``session_factory`` is a SQLAlchemy sessionmaker (the app's
    SessionLocal in production, the test sessionmaker in tests).
    Raises ValueError for an invalid target (before touching the DB).
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    target = _resolve_target(target_version)

    from sqlalchemy import update

    from app.models import MemoryRecord
    from app.security import decrypt_text, encrypt_text_with_version

    report = RotationReport(target_version=target, dry_run=dry_run)

    with session_factory() as db:
        report.total_rows = db.query(MemoryRecord).count()
        report.already_at_target = (
            db.query(MemoryRecord)
            .filter(MemoryRecord.key_version == target)
            .count()
        )

    logger.info(
        "rotation target_version=%d dry_run=%s total_rows=%d "
        "already_at_target=%d to_migrate=%d",
        target,
        dry_run,
        report.total_rows,
        report.already_at_target,
        report.total_rows - report.already_at_target,
    )

    # Rows that failed or were concurrently changed in THIS run are
    # excluded from later batches (they stay off-target and would
    # otherwise be re-selected forever); the next run retries them.
    excluded_ids = set()
    dry_run_offset = 0
    batch_number = 0

    while True:
        with session_factory() as db:
            query = (
                db.query(
                    MemoryRecord.id,
                    MemoryRecord.tenant_id,
                    MemoryRecord.user_id,
                    MemoryRecord.encrypted_content,
                    MemoryRecord.key_version,
                    MemoryRecord.updated_at,
                )
                .filter(MemoryRecord.key_version != target)
                .order_by(MemoryRecord.id)
            )
            if dry_run:
                # Nothing is written, so off-target rows stay
                # selectable: page through them with an offset.
                rows = query.offset(dry_run_offset).limit(batch_size).all()
            else:
                if excluded_ids:
                    query = query.filter(~MemoryRecord.id.in_(excluded_ids))
                rows = query.limit(batch_size).all()

            if not rows:
                break
            batch_number += 1
            batch_migrated = 0
            batch_failed = 0

            for row in rows:
                record_id = row.id
                try:
                    plaintext = decrypt_text(
                        row.encrypted_content,
                        tenant_id=row.tenant_id,
                        user_id=row.user_id,
                        key_version=row.key_version,
                    )
                    new_ciphertext, _ = encrypt_text_with_version(
                        plaintext,
                        tenant_id=row.tenant_id,
                        user_id=row.user_id,
                        key_version=target,
                    )
                except Exception as exc:  # noqa: BLE001 — report & skip row
                    report.failed += 1
                    batch_failed += 1
                    report.failures.append((record_id, type(exc).__name__))
                    excluded_ids.add(record_id)
                    logger.warning(
                        "rotation: record %s failed decryption (%s); "
                        "left untouched",
                        record_id,
                        type(exc).__name__,
                    )
                    continue

                if dry_run:
                    report.migrated += 1
                    batch_migrated += 1
                    continue

                try:
                    # Savepoint per row: one bad UPDATE cannot poison
                    # the rest of the batch. The WHERE guard pins the
                    # exact bytes that were decrypted, so a concurrent
                    # API update is never overwritten. updated_at is
                    # written back unchanged: rotation is not a user
                    # edit and must not reorder memory lists.
                    with db.begin_nested():
                        result = db.execute(
                            update(MemoryRecord)
                            .where(
                                MemoryRecord.id == record_id,
                                MemoryRecord.encrypted_content
                                == row.encrypted_content,
                                MemoryRecord.key_version == row.key_version,
                            )
                            .values(
                                encrypted_content=new_ciphertext,
                                key_version=target,
                                updated_at=row.updated_at,
                            )
                        )
                except Exception as exc:  # noqa: BLE001 — report & skip row
                    report.failed += 1
                    batch_failed += 1
                    report.failures.append((record_id, type(exc).__name__))
                    excluded_ids.add(record_id)
                    logger.warning(
                        "rotation: record %s failed update (%s); "
                        "left untouched",
                        record_id,
                        type(exc).__name__,
                    )
                    continue

                if result.rowcount == 1:
                    report.migrated += 1
                    batch_migrated += 1
                else:
                    report.skipped_concurrent += 1
                    excluded_ids.add(record_id)
                    logger.warning(
                        "rotation: record %s changed concurrently; "
                        "skipped for the next run",
                        record_id,
                    )

            if dry_run:
                dry_run_offset += len(rows)
            else:
                db.commit()
            logger.info(
                "rotation batch %d: migrated=%d failed=%d "
                "(cumulative migrated=%d failed=%d skipped_concurrent=%d)",
                batch_number,
                batch_migrated,
                batch_failed,
                report.migrated,
                report.failed,
                report.skipped_concurrent,
            )

    return report


def _default_session_factory():
    """Session factory from the app settings (DATABASE_URL + keyring env)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.config import get_settings

    engine = create_engine(get_settings().database_url, pool_pre_ping=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def main(argv: Optional[List[str]] = None, session_factory: Optional[Callable] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rotate_encryption_keys.py",
        description=(
            "Re-encrypt memory_records rows to per-tenant HKDF DEKs "
            "(see module docstring). Configuration comes from the "
            "service environment (DATABASE_URL, ENCRYPTION_KEYS, ...)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report counts (incl. test-decryption failures); write nothing",
    )
    parser.add_argument(
        "--target-version",
        type=int,
        default=None,
        help="HKDF key_version to rotate to (default: 100 + active master version)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"rows per batch/commit (default: {DEFAULT_BATCH_SIZE})",
    )
    args = parser.parse_args(argv)

    if args.batch_size < 1:
        logger.error("--batch-size must be >= 1")
        return 2

    if session_factory is None:
        if not os.getenv("DATABASE_URL"):
            logger.error(
                "DATABASE_URL is not set. Run with the service "
                "environment loaded (DATABASE_URL, ENCRYPTION_KEY / "
                "ENCRYPTION_KEYS, SERVICE_API_KEYS, ...)."
            )
            return 2
        try:
            session_factory = _default_session_factory()
        except RuntimeError as exc:
            logger.error("configuration error: %s", exc)
            return 2

    try:
        report = rotate(
            session_factory,
            target_version=args.target_version,
            batch_size=args.batch_size,
            dry_run=args.dry_run,
        )
    except ValueError as exc:
        logger.error("refused: %s", exc)
        return 2
    except RuntimeError as exc:
        logger.error("configuration error: %s", exc)
        return 2

    for record_id, error_type in report.failures:
        print(f"failed id={record_id} error={error_type}")
    print(
        f"target_version={report.target_version} "
        f"dry_run={'true' if report.dry_run else 'false'} "
        f"total_rows={report.total_rows} "
        f"already_at_target={report.already_at_target} "
        f"migrated={report.migrated} "
        f"failed={report.failed} "
        f"skipped_concurrent={report.skipped_concurrent}"
    )
    if report.dry_run:
        print("dry-run: nothing was written")
        return 1 if report.failed else 0
    if not report.complete:
        print(
            "rotation incomplete: failed/skipped rows remain off-target; "
            "fix the cause and re-run (committed batches stay migrated)"
        )
        return 1
    print("rotation complete: every row is at the target version")
    return 0


if __name__ == "__main__":
    sys.exit(main())
