from __future__ import annotations

"""restore.py - restore a chat_manager backup into a target database.

Never overwrites an existing target unless replace=True is explicitly
passed.  When replacing, the existing database is preserved (online
backup into the backups dir) and the original files are renamed aside
(kept permanently) before the restored file is placed into place.

No conversation content is ever logged or printed.
"""

import argparse
import logging
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Union

import backup as _backup

logger = logging.getLogger("chat_manager.restore")

PathLike = Union[str, Path]


class RestoreError(Exception):
    """Raised when a restore cannot be performed safely."""


@dataclass
class RestoreResult:
    restored_path: Path
    preserved_copy: Optional[Path]
    verified: bool
    schema_version: int
    counts: dict = field(default_factory=dict)
    kept_originals: list = field(default_factory=list)


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")


def _utc_stamp_z() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _ro_uri(path: Path) -> str:
    return Path(path).resolve().as_uri() + "?mode=ro"


def _target_files(target: Path) -> list[Path]:
    files = [target]
    for suffix in ("-wal", "-shm"):
        p = Path(str(target) + suffix)
        if p.exists():
            files.append(p)
    return files


def _verify_target(path: Path) -> tuple[bool, int, dict]:
    """Return (ok, schema_version, counts) for a target database file."""
    try:
        conn = sqlite3.connect(_ro_uri(path), uri=True)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            ok = bool(row) and row[0] == "ok"
            if not ok:
                return False, 0, {}
            try:
                ver = conn.execute(
                    "SELECT MAX(version) FROM schema_migrations"
                ).fetchone()[0]
                schema_version = int(ver) if ver is not None else 0
            except sqlite3.Error:
                schema_version = 0
            counts = {}
            for table in (
                "conversations",
                "turns",
                "messages",
                "attachments",
                "summaries",
            ):
                try:
                    counts[table] = conn.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0]
                except sqlite3.Error:
                    counts[table] = -1
            return True, schema_version, counts
        finally:
            conn.close()
    except sqlite3.Error:
        return False, 0, {}


def _preserve_existing(
    target: Path, preserve_dir: Path, stamp: str
) -> Path:
    """Online-backup the existing target into preserve_dir; return the new path."""
    preserve_dir.mkdir(parents=True, exist_ok=True)
    dest = preserve_dir / f"chat_{stamp}_prerestore.db"
    partial = preserve_dir / f"chat_{stamp}_prerestore.db.partial"
    if partial.exists():
        partial.unlink()
    src = sqlite3.connect(_ro_uri(target), uri=True)
    try:
        dst = sqlite3.connect(str(partial))
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()
    try:
        result = _backup.verify_backup(partial)
        # A damaged search index is derived data: preserving a database whose index is broken must still work.
        index_only = bool(result.problems) and all(p.startswith(_backup.FTS_PROBLEM_PREFIX) for p in result.problems)
        if not result.ok and not index_only:
            raise RestoreError(
                "pre-restore preservation failed verification: "
                + "; ".join(result.problems)
            )
    except RestoreError:
        try:
            partial.unlink()
        except OSError:
            pass
        raise
    except Exception as exc:
        try:
            partial.unlink()
        except OSError:
            pass
        raise RestoreError(f"pre-restore preservation failed: {exc}") from exc
    os.replace(partial, dest)
    # Write a manifest for the preserved copy.
    try:
        manifest = {
            "sha256": result.sha256,
            "size": dest.stat().st_size,
            "schema_version": result.schema_version,
            "counts": result.counts,
            "created_utc": _utcnow(),
            "db_id": None,
            "source": str(target),
        }
        try:
            conn = sqlite3.connect(_ro_uri(dest), uri=True)
            try:
                row = conn.execute(
                    "SELECT value FROM app_meta WHERE key='db_id'"
                ).fetchone()
                if row:
                    manifest["db_id"] = row[0]
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        import json

        (dest.with_suffix(dest.suffix + ".json")).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass
    return dest


def _sidecars(target: Path) -> list[Path]:
    """Existing -wal / -shm / -journal / .restoring leftovers next to a target path."""
    out = []
    for suffix in ("-wal", "-shm", "-journal", ".restoring", ".restoring-wal", ".restoring-shm", ".restoring-journal"):
        p = Path(str(target) + suffix)
        if p.exists():
            out.append(p)
    return out


def _build_restoring(backup_path: Path, restoring: Path, expect) -> tuple:
    """Copy the backup into ``restoring`` with the online backup API and verify it against the backup's own verify result."""
    src = sqlite3.connect(_ro_uri(backup_path), uri=True)
    try:
        dst = sqlite3.connect(str(restoring), isolation_level=None)
        try:
            src.backup(dst)
            mode = dst.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            if str(mode).lower() != "delete":
                raise RestoreError(f"could not switch the restored copy out of WAL mode (got {mode})")
        finally:
            dst.close()
    finally:
        src.close()
    return _check_installed(restoring, expect, "restored copy")


def _check_installed(path: Path, expect, what: str) -> tuple:
    """Full check of a restored file: integrity, same schema version and row counts as the backup, FTS integrity."""
    for leftover in (Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        if leftover.exists():
            raise RestoreError(f"{what}: unexpected sidecar file {leftover.name} next to {path.name}")
    ok, schema_version, counts = _verify_target(path)
    if not ok:
        raise RestoreError(f"{what} failed integrity verification")
    if schema_version != expect.schema_version:
        raise RestoreError(f"{what}: schema version {schema_version} != backup's {expect.schema_version}")
    # _verify_target counts the 5 data tables; the backup's own counts may list more (e.g. app_meta). Compare those 5.
    expected = {k: expect.counts.get(k) for k in counts}
    if counts != expected:
        raise RestoreError(f"{what}: row counts {counts} differ from the backup's {expected}")
    problems = _backup._fts_problems_of_backup(path)
    if problems:
        raise RestoreError(f"{what}: search index check failed: {problems}")
    return ok, schema_version, counts


def _acquire_exclusive(target: Path):
    """Return (connection, None) holding an exclusive lock, or (None, reason) when the file is unreadable/corrupt.

    Raises RestoreError("in use") when another process holds the database.
    """
    conn = sqlite3.connect(str(target), timeout=2.0, isolation_level=None)
    try:
        conn.execute("BEGIN EXCLUSIVE")
        return conn, None
    except sqlite3.OperationalError as exc:
        conn.close()
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            raise RestoreError("database is in use; stop the service first") from exc
        return None, str(exc)
    except sqlite3.DatabaseError as exc:
        conn.close()
        return None, str(exc)


def restore_backup(
    backup_path: PathLike,
    target_db: PathLike,
    *,
    replace: bool = False,
    preserve_dir: Optional[PathLike] = None,
) -> RestoreResult:
    """Restore a backup into target_db.

    * The backup is fully verified first (integrity, foreign keys, schema, search index, sha256 sidecar).
    * A target that does not exist must have NO stray -wal/-shm/-journal/.restoring files next to it. A stale
      WAL would otherwise be replayed over the restored file, so the restore refuses and tells you which
      files to inspect. Nothing is deleted automatically.
    * An existing target is only replaced with replace=True: it is preserved first (online backup, or - when
      it is unreadable - kept by renaming), then swapped, then the installed file is verified again.
      Any failure puts the originals back. Originals are never deleted.
    """
    backup_path = Path(backup_path)
    target = Path(target_db)
    if not backup_path.exists():
        raise RestoreError(f"backup not found: {backup_path}")
    for bad in (Path(str(backup_path) + "-wal"), Path(str(backup_path) + "-shm")):
        if bad.exists() and bad.stat().st_size > 0:
            raise RestoreError(f"backup has a non-empty {bad.name} sidecar, so it is not a standalone backup")
    if target.resolve() == backup_path.resolve():
        raise RestoreError("target and backup are the same file")

    try:
        verify = _backup.verify_backup(backup_path)
    except Exception as exc:
        raise RestoreError(f"backup verification failed: {exc}") from exc
    if not verify.ok:
        raise RestoreError("backup failed verification: " + "; ".join(verify.problems))

    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = _utc_stamp_z()
    restoring = Path(str(target) + ".restoring")

    if not target.exists():
        stray = _sidecars(target)
        if stray:
            raise RestoreError(
                "refusing to restore: unexpected files next to the target ("
                + ", ".join(f"{p.name} {p.stat().st_size} bytes" for p in stray)
                + "). A stale -wal could override the backup. Inspect them and move them away yourself; nothing was changed."
            )
        try:
            _build_restoring(backup_path, restoring, verify)
            os.replace(restoring, target)
            try:
                ok, schema_version, counts = _check_installed(target, verify, "installed database")
            except Exception:
                failed = Path(str(target) + f".failed_{stamp}")
                try:
                    os.replace(target, failed)  # keep for inspection, never delete
                except OSError:
                    pass
                raise
            return RestoreResult(restored_path=target, preserved_copy=None, verified=True, schema_version=schema_version, counts=counts)
        except RestoreError:
            _unlink_quiet(restoring)
            raise
        except Exception as exc:
            _unlink_quiet(restoring)
            raise RestoreError(f"restore failed: {exc}") from exc

    if not replace:
        raise RestoreError("target database already exists; pass replace=True to overwrite")

    # ---- replace an existing database ----
    for stale in (restoring, Path(str(restoring) + "-wal"), Path(str(restoring) + "-shm")):
        _unlink_quiet(stale)  # our own temporary name from an earlier failed attempt
    lock_conn, unreadable = _acquire_exclusive(target)
    try:
        preserved = None
        if lock_conn is not None:
            try:
                lock_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            pdir = Path(preserve_dir) if preserve_dir is not None else target.parent / "backups"
            preserved = _preserve_existing(target, pdir, stamp)
        else:
            logger.warning("existing database is unreadable (%s); it is kept by renaming, not by online backup", unreadable)
        try:
            _build_restoring(backup_path, restoring, verify)
        except Exception:
            _unlink_quiet(restoring)
            raise
    except RestoreError:
        _release(lock_conn)
        raise
    except Exception as exc:
        _release(lock_conn)
        raise RestoreError(f"restore failed: {exc}") from exc
    _release(lock_conn)  # release BEFORE renaming (Windows sharing violation)

    renamed: list[tuple[Path, Path]] = []
    try:
        for f in _target_files(target):
            aside = Path(str(f) + f".replaced_{stamp}")
            os.replace(f, aside)
            renamed.append((f, aside))
        os.replace(restoring, target)
    except Exception as exc:
        _put_back(renamed)
        _unlink_quiet(restoring)
        raise RestoreError("database is in use; stop the service first") from exc
    try:
        ok, schema_version, counts = _check_installed(target, verify, "installed database")
    except Exception as exc:
        failed = Path(str(target) + f".failed_{stamp}")
        try:
            os.replace(target, failed)  # keep for inspection, never delete
        except OSError:
            pass
        _put_back(renamed)
        raise RestoreError(f"final verification failed, originals restored: {exc}") from exc
    return RestoreResult(
        restored_path=target, preserved_copy=preserved, verified=True, schema_version=schema_version, counts=counts,
        kept_originals=[aside for _, aside in renamed],
    )


def _unlink_quiet(p: Path) -> None:
    try:
        Path(p).unlink()
    except OSError:
        pass


def _release(conn) -> None:
    if conn is None:
        return
    for stmt in ("ROLLBACK",):
        try:
            conn.execute(stmt)
        except sqlite3.Error:
            pass
    try:
        conn.close()
    except sqlite3.Error:
        pass


def _put_back(renamed) -> None:
    for orig, aside in reversed(renamed):
        try:
            if aside.exists():
                os.replace(aside, orig)
        except OSError:
            pass


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Restore a chat_manager backup.")
    parser.add_argument("backup", help="Path to the backup .db file")
    parser.add_argument("--db", required=True, help="Target database path")
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Replace an existing target database (preserves the original)",
    )
    parser.add_argument(
        "--preserve-dir",
        default=None,
        help="Directory for the preserved pre-restore copy (default: <target dir>/backups)",
    )
    args = parser.parse_args(argv)
    try:
        result = restore_backup(
            args.backup,
            args.db,
            replace=args.replace,
            preserve_dir=args.preserve_dir,
        )
    except RestoreError as exc:
        print(f"restore failed: {exc}", file=sys.stderr)
        return 1
    print(f"restored: {result.restored_path}")
    print(f"verified: {result.verified}")
    print(f"schema_version: {result.schema_version}")
    if result.preserved_copy is not None:
        print(f"preserved_copy: {result.preserved_copy}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
