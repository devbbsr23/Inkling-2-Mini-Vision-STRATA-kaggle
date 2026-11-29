from __future__ import annotations

"""backup.py - safe, online backups for the chat_manager SQLite database.

Never copies the live .db file directly. Uses the sqlite3 online backup API
from a read-only connection of the source into a temporary ``.partial`` file
in the backup directory. The partial file is verified before being renamed
into place. Rotation only removes *scheduled* backups (files matching
``chat_YYYYmmddTHHMMSSZ.db`` with no label); labelled backups are never
rotated.

Windows-safe: uses pathlib, os.replace, and URI-encoded read-only paths.
"""

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Union

logger = logging.getLogger("chat_manager.backup")

PathLike = Union[str, Path]

# Tables whose row counts are recorded in manifests / verify results.
_COUNT_TABLES = (
    "app_meta",
    "conversations",
    "turns",
    "messages",
    "attachments",
    "summaries",
)

_SCHEDULED_NAME_RE = re.compile(r"^chat_\d{8}T\d{6}Z\.db$")


class BackupError(Exception):
    """Raised when a backup cannot be created or verified."""


@dataclass
class BackupResult:
    path: Path
    sha256: str
    size: int
    schema_version: int
    counts: dict
    created_utc: str
    db_id: Optional[str]


@dataclass
class VerifyResult:
    ok: bool
    problems: list
    schema_version: int
    counts: dict
    sha256: str
    fts_ok: bool = True


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _read_only_uri(path: Path) -> str:
    # Build a file: URI with mode=ro so the source is never modified.
    abs_path = Path(path).resolve()
    return abs_path.as_uri() + "?mode=ro"


def _open_source_ro(path: Path) -> sqlite3.Connection:
    uri = _read_only_uri(path)
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _counts(conn: sqlite3.Connection) -> dict:
    counts: dict = {}
    for table in _COUNT_TABLES:
        try:
            row = conn.execute(f"SELECT count(*) AS c FROM {table}").fetchone()
            counts[table] = int(row["c"]) if row is not None else 0
        except sqlite3.Error:
            counts[table] = -1
    return counts


def _schema_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT max(version) AS v FROM schema_migrations").fetchone()
        if row is None or row["v"] is None:
            return 0
        return int(row["v"])
    except sqlite3.Error:
        return 0


def _db_id(conn: sqlite3.Connection) -> Optional[str]:
    try:
        row = conn.execute(
            "SELECT value FROM app_meta WHERE key = 'db_id'"
        ).fetchone()
        return str(row["value"]) if row is not None else None
    except sqlite3.Error:
        return None


def _manifest_path(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".json")


def _load_manifest(db_path: Path) -> Optional[dict]:
    mp = _manifest_path(db_path)
    if not mp.exists():
        return None
    try:
        with open(mp, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _write_manifest(db_path: Path, manifest: dict) -> None:
    mp = _manifest_path(db_path)
    with open(mp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2, sort_keys=True)


FTS_PROBLEM_PREFIX = "messages_fts"


def fts_integrity_problems(conn: sqlite3.Connection) -> list:
    """Run FTS5's own integrity-check (rank=1 also compares the index with the messages table).

    The old "row counts equal" test was meaningless: for an external-content table count(*) is read from
    ``messages``, so it always matched, even with an empty index. Needs a WRITABLE connection - SQLite
    refuses the command on a read-only one. It changes no data.
    """
    try:
        conn.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES('integrity-check', 1)")
    except sqlite3.Error as e:
        return [f"{FTS_PROBLEM_PREFIX} integrity-check failed: {e}"]
    return []


def _fts_problems_of_backup(p: Path) -> list:
    """Check the search index of a standalone backup file on a private temporary copy.

    The backup itself is only ever opened read-only (its sha256 must not change), so the writable check runs
    on a throw-away copy that is deleted afterwards.
    """
    wal = Path(str(p) + "-wal")
    try:
        if wal.exists() and wal.stat().st_size > 0:
            return [f"{FTS_PROBLEM_PREFIX}: backup has a non-empty -wal sidecar, so it is not a standalone backup"]
    except OSError:
        pass
    try:
        with tempfile.TemporaryDirectory(prefix="chatmgr_verify_") as td:
            tmp = Path(td) / "copy.db"
            shutil.copyfile(p, tmp)
            conn = sqlite3.connect(str(tmp), isolation_level=None)
            try:
                return fts_integrity_problems(conn)
            finally:
                conn.close()
    except OSError as e:
        return [f"{FTS_PROBLEM_PREFIX} could not be checked: {e}"]


def verify_backup(path: PathLike) -> VerifyResult:
    """Verify a backup file. Returns a VerifyResult; never raises for bad files."""
    p = Path(path)
    problems: list = []
    sha = ""
    schema_version = 0
    counts: dict = {}

    if not p.exists():
        return VerifyResult(False, ["file does not exist"], 0, {}, "")

    try:
        sha = _sha256_file(p)
    except OSError as e:
        return VerifyResult(False, [f"cannot read file: {e}"], 0, {}, "")

    try:
        conn = _open_source_ro(p)
    except sqlite3.Error as e:
        return VerifyResult(False, [f"cannot open database: {e}"], 0, {}, sha)

    try:
        # integrity_check
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            vals = [str(r[0]) for r in rows]
            if vals != ["ok"]:
                problems.append(f"integrity_check failed: {vals}")
        except sqlite3.Error as e:
            problems.append(f"integrity_check error: {e}")

        # foreign_key_check
        try:
            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_rows:
                problems.append(f"foreign_key_check failed: {len(fk_rows)} row(s)")
        except sqlite3.Error as e:
            problems.append(f"foreign_key_check error: {e}")

        # schema_migrations readable with max(version) >= 1
        try:
            row = conn.execute("SELECT max(version) AS v FROM schema_migrations").fetchone()
            schema_version = int(row["v"]) if row and row["v"] is not None else 0
            if schema_version < 1:
                problems.append("schema_migrations missing or empty (version < 1)")
        except sqlite3.Error as e:
            problems.append(f"schema_migrations unreadable: {e}")
            schema_version = 0

        counts = _counts(conn)

        # sidecar manifest sha256 check (skip when verifying a fresh .partial)
        manifest = _load_manifest(p)
        if manifest is not None:
            m_sha = manifest.get("sha256")
            if m_sha and m_sha != sha:
                problems.append("sidecar manifest sha256 mismatch")
    finally:
        conn.close()

    # Search index: real FTS5 integrity-check, on a temporary copy (see _fts_problems_of_backup).
    fts_problems = _fts_problems_of_backup(p)
    problems.extend(fts_problems)

    ok = not problems
    return VerifyResult(ok, problems, schema_version, counts, sha, fts_ok=not fts_problems)


def create_backup(
    db_path: PathLike,
    backup_dir: PathLike,
    *,
    label: str = "",
    keep: int = 14,
    allow_damaged_index: bool = False,
) -> BackupResult:
    """Create a verified backup of ``db_path`` into ``backup_dir``.

    Returns a BackupResult. Raises BackupError on failure.

    A damaged search index is derived data and can be rebuilt from ``messages``, so ``allow_damaged_index=True``
    still takes the backup (recorded as ``fts_ok: false`` in the sidecar). Any other problem always fails.
    """
    src = Path(db_path)
    bdir = Path(backup_dir)

    if not src.exists():
        raise BackupError(f"source database does not exist: {src}")

    bdir.mkdir(parents=True, exist_ok=True)

    safe_label = re.sub(r"[^A-Za-z0-9_.-]", "_", label).strip("_") if label else ""
    # Never overwrite an existing backup: if the name is taken (same second), wait for the next second.
    for _attempt in range(50):
        stamp = _utc_stamp()
        name = f"chat_{stamp}"
        if safe_label:
            name += f"_{safe_label}"
        name += ".db"
        final_path = bdir / name
        if not final_path.exists() and not (bdir / (name + ".partial")).exists():
            break
        time.sleep(0.25)
    else:
        raise BackupError("could not allocate a unique backup name")
    partial_path = bdir / (name + ".partial")

    # Remove a stale partial from a previous failed run.
    try:
        if partial_path.exists():
            partial_path.unlink()
    except OSError:
        pass

    try:
        src_conn = _open_source_ro(src)
        try:
            dst_conn = sqlite3.connect(str(partial_path), isolation_level=None)
            try:
                src_conn.backup(dst_conn)
                dst_conn.execute("PRAGMA journal_mode=DELETE")
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
    except (sqlite3.Error, OSError) as e:
        try:
            if partial_path.exists():
                partial_path.unlink()
        except OSError:
            pass
        raise BackupError(f"backup failed: {e}") from e

    # Verify the partial before renaming.
    verify = verify_backup(partial_path)
    only_index_damaged = bool(verify.problems) and all(pr.startswith(FTS_PROBLEM_PREFIX) for pr in verify.problems)
    if not verify.ok and not (allow_damaged_index and only_index_damaged):
        try:
            partial_path.unlink()
        except OSError:
            pass
        hint = " (only the search index is damaged: run 'reindex', or back up with allow_damaged_index)" if only_index_damaged else ""
        raise BackupError(f"backup verification failed: {verify.problems}{hint}")
    if not verify.ok:
        logger.warning("backup %s taken with a damaged search index; run reindex", name)

    # Rename into place.
    try:
        os.replace(partial_path, final_path)
    except OSError as e:
        try:
            if partial_path.exists():
                partial_path.unlink()
        except OSError:
            pass
        raise BackupError(f"failed to finalize backup: {e}") from e

    # Read db_id from the verified backup.
    db_id: Optional[str] = None
    try:
        conn = _open_source_ro(final_path)
        try:
            db_id = _db_id(conn)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        db_id = None

    size = final_path.stat().st_size
    created_utc = _utcnow()
    manifest = {
        "sha256": verify.sha256,
        "size": size,
        "schema_version": verify.schema_version,
        "counts": verify.counts,
        "created_utc": created_utc,
        "db_id": db_id,
        "source_path": str(src),
        "label": safe_label,
        "fts_ok": verify.fts_ok,
    }
    try:
        _write_manifest(final_path, manifest)
    except OSError as e:
        logger.warning("failed to write manifest: %s", e)

    # Rotation: only scheduled backups (no label) are rotated.
    try:
        _rotate(bdir, keep)
    except Exception as e:  # rotation failure must not fail the backup
        logger.warning("rotation failed: %s", e)

    return BackupResult(
        path=final_path,
        sha256=verify.sha256,
        size=size,
        schema_version=verify.schema_version,
        counts=verify.counts,
        created_utc=created_utc,
        db_id=db_id,
    )


def _rotate(backup_dir: Path, keep: int) -> None:
    if keep < 1:
        keep = 1
    scheduled = []
    for f in backup_dir.glob("chat_*.db"):
        if _SCHEDULED_NAME_RE.match(f.name):
            scheduled.append(f)
    scheduled.sort(key=lambda p: p.name, reverse=True)
    for old in scheduled[keep:]:
        try:
            old.unlink()
        except OSError:
            pass
        mp = _manifest_path(old)
        try:
            if mp.exists():
                mp.unlink()
        except OSError:
            pass


def list_backups(backup_dir: PathLike) -> list:
    """Return a list of backup dicts, newest first."""
    bdir = Path(backup_dir)
    if not bdir.exists():
        return []
    out = []
    for f in bdir.glob("chat_*.db"):
        try:
            st = f.stat()
        except OSError:
            continue
        manifest = _load_manifest(f)
        created = None
        label = ""
        if manifest:
            created = manifest.get("created_utc")
            label = manifest.get("label", "")
        if not created:
            try:
                created = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%S.%fZ"
                )
            except Exception:
                created = ""
        if not label:
            m = re.match(r"^chat_\d{8}T\d{6}Z(?:_(.+))?\.db$", f.name)
            if m and m.group(1):
                label = m.group(1)
        out.append(
            {
                "path": str(f),
                "size": st.st_size,
                "created": created,
                "label": label,
            }
        )
    out.sort(key=lambda d: d.get("created") or "", reverse=True)
    return out


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="chat_manager backup tool")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_create = sub.add_parser("create", help="create a backup")
    p_create.add_argument("--db", required=True, help="source database path")
    p_create.add_argument("--dir", required=True, help="backup directory")
    p_create.add_argument("--keep", type=int, default=14, help="keep N scheduled backups")
    p_create.add_argument("--label", default="", help="optional label")
    p_create.add_argument("--allow-damaged-index", action="store_true", help="back up even if only the search index is damaged")

    p_verify = sub.add_parser("verify", help="verify a backup file")
    p_verify.add_argument("file", help="backup file to verify")

    p_list = sub.add_parser("list", help="list backups")
    p_list.add_argument("--dir", required=True, help="backup directory")

    args = parser.parse_args(argv)

    if args.cmd == "create":
        try:
            result = create_backup(args.db, args.dir, label=args.label, keep=args.keep, allow_damaged_index=args.allow_damaged_index)
        except BackupError as e:
            print(f"backup failed: {e}", file=sys.stderr)
            return 1
        print(f"backup created: {result.path}")
        print(f"  sha256: {result.sha256}")
        print(f"  size: {result.size} bytes")
        print(f"  schema_version: {result.schema_version}")
        print(f"  db_id: {result.db_id}")
        return 0

    if args.cmd == "verify":
        result = verify_backup(args.file)
        if result.ok:
            print(f"OK: {args.file}")
            print(f"  schema_version: {result.schema_version}")
            print(f"  sha256: {result.sha256}")
            return 0
        print(f"FAILED: {args.file}", file=sys.stderr)
        for p in result.problems:
            print(f"  - {p}", file=sys.stderr)
        return 1

    if args.cmd == "list":
        backups = list_backups(args.dir)
        if not backups:
            print("no backups found")
            return 0
        for b in backups:
            print(f"{b['created']}  {b['size']:>12}  {b['label'] or '(scheduled)'}  {b['path']}")
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
