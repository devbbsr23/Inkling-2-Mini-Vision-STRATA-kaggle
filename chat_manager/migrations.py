"""Schema migrations for the chat_manager SQLite backend.

Applies versioned migrations (migration 1 = schema.sql) to a SQLite
database in an atomic, checksum-verified manner.

Windows-safe: uses pathlib, UTF-8 text, and sqlite3's statement
accumulation to handle triggers containing semicolons inside BEGIN...END.
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, NamedTuple, Optional

_MODULE_DIR = Path(__file__).resolve().parent


class MigrationError(Exception):
    """Raised when a migration fails or a checksum mismatch is detected."""


class SchemaVersionError(MigrationError):
    """Raised when the database schema version is newer than the code."""


class Migration(NamedTuple):
    version: int
    name: str
    sql: str


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _load_schema_sql(filename: str = "schema.sql") -> str:
    # Migration files are never edited once released: their checksum is stored in every database that applied them.
    return (_MODULE_DIR / filename).read_text(encoding="utf-8")


MIGRATIONS: list[Migration] = [
    Migration(version=1, name="initial_schema", sql=_load_schema_sql("schema.sql")),
    Migration(version=2, name="phase2_1_corrections", sql=_load_schema_sql("schema_v2.sql")),
]

LATEST_VERSION: int = max(m.version for m in MIGRATIONS)


def _checksum(sql: str) -> str:
    normalized = sql.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def ensure_migration_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL,
            checksum TEXT NOT NULL
        )
        """
    )


def current_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    except sqlite3.Error:
        return 0
    if row is None or row[0] is None:
        return 0
    return int(row[0])


def pending(
    conn: sqlite3.Connection,
    migrations: Optional[list[Migration]] = None,
) -> list[Migration]:
    migrations = migrations if migrations is not None else MIGRATIONS
    current = current_version(conn)
    return [m for m in migrations if m.version > current]


def _split_statements(sql: str) -> list[str]:
    """Split a SQL script into statements using sqlite3.complete_statement.

    Handles triggers containing ';' inside BEGIN...END blocks.
    """
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            stripped = buffer.strip()
            if stripped:
                statements.append(stripped)
            buffer = ""
    if buffer.strip():
        statements.append(buffer.strip())
    return statements


def _verify_applied(conn: sqlite3.Connection, migrations: list[Migration]) -> None:
    rows = conn.execute(
        "SELECT version, checksum FROM schema_migrations"
    ).fetchall()
    applied = {int(r[0]): r[1] for r in rows}
    for m in migrations:
        if m.version in applied:
            expected = _checksum(m.sql)
            if applied[m.version] != expected:
                raise MigrationError(
                    f"Checksum mismatch for applied migration v{m.version} "
                    f"({m.name}): stored {applied[m.version]} != expected {expected}"
                )


def migrate(
    conn: sqlite3.Connection,
    migrations: Optional[list[Migration]] = None,
    before_apply: Optional[Callable[[int, int], None]] = None,
) -> list[int]:
    """Apply pending migrations in order.

    Each migration is applied atomically: BEGIN IMMEDIATE, run the script
    statement-by-statement, insert the schema_migrations row, COMMIT.
    On any exception the transaction is rolled back and MigrationError is
    re-raised.

    `before_apply(from_version, to_version)` is called once before the first
    migration is applied when from_version > 0. If it raises, nothing is
    applied.

    Returns the list of applied migration versions.
    """
    migrations = migrations if migrations is not None else MIGRATIONS
    migrations = sorted(migrations, key=lambda m: m.version)

    from_version = current_version(conn)  # 0 when the table does not exist yet (nothing is written)

    latest = max((mm.version for mm in migrations), default=0)
    if from_version > latest:
        raise SchemaVersionError(
            f"Database schema version {from_version} is newer than the code "
            f"(latest {latest}); refusing to modify"
        )

    if from_version > 0:
        _verify_applied(conn, migrations)

    to_apply = [mm for mm in migrations if mm.version > from_version]
    if not to_apply:
        return []
    ensure_migration_table(conn)

    if from_version > 0 and before_apply is not None:
        before_apply(from_version, to_apply[-1].version)

    applied: list[int] = []
    for m in to_apply:
        try:
            conn.execute("BEGIN IMMEDIATE")
            for stmt in _split_statements(m.sql):
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at, checksum) "
                "VALUES (?, ?, ?, ?)",
                (m.version, m.name, _utcnow(), _checksum(m.sql)),
            )
            conn.execute("COMMIT")
            applied.append(m.version)
        except Exception as exc:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            if isinstance(exc, MigrationError):
                raise
            raise MigrationError(
                f"Migration v{m.version} ({m.name}) failed: {exc}"
            ) from exc

    return applied
