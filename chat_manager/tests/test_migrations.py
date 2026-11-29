"""Tests for migrations.py.

Covers: apply v1 on a fresh DB, idempotency, sequential v2 application,
failing migration rollback, newer-DB SchemaVersionError, tampered checksum
detection, before_apply callback semantics, and current_version on a DB
without the table.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
_PROJECT_DIR = _TESTS_DIR.parent
if str(_PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(_PROJECT_DIR))

import migrations  # noqa: E402
from migrations import (  # noqa: E402
    Migration,
    MigrationError,
    SchemaVersionError,
    current_version,
    ensure_migration_table,
    migrate,
    pending,
)


def _fresh_conn(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


class MigrationsTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "test.db"

    def _conn(self) -> sqlite3.Connection:
        return _fresh_conn(self.db_path)


class TestApplyV1(MigrationsTestBase):
    def test_apply_v1_creates_all_objects(self) -> None:
        conn = self._conn()
        try:
            applied = migrate(conn, migrations=[migrations.MIGRATIONS[0]])
            self.assertEqual(applied, [1])
            self.assertEqual(current_version(conn), 1)

            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            expected_tables = {
                "app_meta",
                "conversations",
                "turns",
                "messages",
                "attachments",
                "summaries",
                "messages_fts",
                "schema_migrations",
            }
            self.assertTrue(expected_tables.issubset(tables), tables)

            indexes = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            expected_indexes = {
                "idx_conversations_activity",
                "idx_turns_conversation_started",
                "idx_messages_turn_id",
                "idx_messages_conversation_status",
                "idx_attachments_message_id",
                "idx_attachments_sha256",
                "idx_summaries_conversation_active",
            }
            self.assertTrue(expected_indexes.issubset(indexes), indexes)

            triggers = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'"
                ).fetchall()
            }
            expected_triggers = {
                "messages_ai",
                "messages_au",
                "messages_ad",
                "messages_no_delete",
                "messages_complete_immutable",
                "messages_seq_immutable",
            }
            self.assertTrue(expected_triggers.issubset(triggers), triggers)

            # FTS5 virtual table is queryable
            row = conn.execute("SELECT count(*) FROM messages_fts").fetchone()
            self.assertEqual(row[0], 0)

            # schema_migrations row recorded
            row = conn.execute(
                "SELECT version, name, checksum FROM schema_migrations WHERE version=1"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["name"], "initial_schema")
            self.assertEqual(len(row["checksum"]), 64)
        finally:
            conn.close()


class TestIdempotency(MigrationsTestBase):
    def test_migrate_twice_second_returns_empty(self) -> None:
        conn = self._conn()
        try:
            first = migrate(conn)
            self.assertEqual(first, [1, 2])
            second = migrate(conn)
            self.assertEqual(second, [])
            self.assertEqual(current_version(conn), 2)
        finally:
            conn.close()


class TestSequentialV2(MigrationsTestBase):
    def test_v2_applied_after_v1(self) -> None:
        v2 = Migration(
            version=2,
            name="test_v2_table",
            sql="CREATE TABLE test_v2_table (id INTEGER PRIMARY KEY, value TEXT);",
        )
        conn = self._conn()
        try:
            applied = migrate(conn, migrations=[migrations.MIGRATIONS[0], v2])
            self.assertEqual(applied, [1, 2])
            self.assertEqual(current_version(conn), 2)
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='test_v2_table'"
            ).fetchone()
            self.assertIsNotNone(row)
            # v1 row still present
            row = conn.execute(
                "SELECT version FROM schema_migrations WHERE version=1"
            ).fetchone()
            self.assertIsNotNone(row)
        finally:
            conn.close()


class TestFailingMigrationRollback(MigrationsTestBase):
    def test_failing_v3_rolls_back_fully(self) -> None:
        v2 = Migration(
            version=2,
            name="test_v2_table",
            sql="CREATE TABLE test_v2_table (id INTEGER PRIMARY KEY, value TEXT);",
        )
        v3 = Migration(
            version=3,
            name="failing_v3",
            sql=(
                "CREATE TABLE test_v3_table (id INTEGER PRIMARY KEY);\n"
                "INSERT INTO nonexistent_table (id) VALUES (1);\n"
            ),
        )
        conn = self._conn()
        try:
            self.assertEqual(migrate(conn, migrations=[migrations.MIGRATIONS[0], v2]), [1, 2])
            with self.assertRaises(MigrationError):
                migrate(conn, migrations=[migrations.MIGRATIONS[0], v2, v3])
            # v3 failed: version stays 2 and its earlier statement left no table behind
            self.assertEqual(current_version(conn), 2)
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='test_v3_table'"
            ).fetchone()
            self.assertIsNone(row)
            row = conn.execute(
                "SELECT version FROM schema_migrations WHERE version=3"
            ).fetchone()
            self.assertIsNone(row)
        finally:
            conn.close()

    def test_failing_migration_raises_migration_error(self) -> None:
        v3 = Migration(
            version=3,
            name="failing_v3",
            sql="CREATE TABLE test_v3_table (id INTEGER PRIMARY KEY);\n"
            "INSERT INTO nonexistent_table (id) VALUES (1);\n",
        )
        conn = self._conn()
        try:
            with self.assertRaises(MigrationError):
                migrate(conn, migrations=[migrations.MIGRATIONS[0], v3])
            self.assertEqual(current_version(conn), 1)
        finally:
            conn.close()


class TestNewerDatabase(MigrationsTestBase):
    def test_newer_db_raises_schema_version_error(self) -> None:
        conn = self._conn()
        try:
            migrate(conn)
            # Simulate a newer DB by inserting a v99 row directly
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at, checksum) "
                "VALUES (99, 'future', '2026-01-01T00:00:00.000000Z', 'deadbeef')"
            )
            with self.assertRaises(SchemaVersionError):
                migrate(conn)
            # DB not modified: v99 row still present, no new rows
            rows = conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
            self.assertEqual([r[0] for r in rows], [1, 2, 99])
        finally:
            conn.close()


class TestTamperedChecksum(MigrationsTestBase):
    def test_tampered_checksum_raises_migration_error(self) -> None:
        conn = self._conn()
        try:
            migrate(conn)
            conn.execute(
                "UPDATE schema_migrations SET checksum='tampered' WHERE version=1"
            )
            with self.assertRaises(MigrationError):
                migrate(conn)
        finally:
            conn.close()


class TestBeforeApply(MigrationsTestBase):
    def test_before_apply_called_only_when_from_version_positive(self) -> None:
        calls: list[tuple[int, int]] = []

        def callback(from_v: int, to_v: int) -> None:
            calls.append((from_v, to_v))

        conn = self._conn()
        try:
            # Fresh DB: from_version == 0, callback must NOT be called
            migrate(conn, migrations=[migrations.MIGRATIONS[0]], before_apply=callback)
            self.assertEqual(calls, [])

            # Now add a v2 and migrate again: from_version == 1, callback called
            v2 = Migration(
                version=2,
                name="test_v2_table",
                sql="CREATE TABLE test_v2_table (id INTEGER PRIMARY KEY);",
            )
            migrate(conn, migrations=[migrations.MIGRATIONS[0], v2], before_apply=callback)
            self.assertEqual(calls, [(1, 2)])
        finally:
            conn.close()

    def test_raising_before_apply_applies_nothing(self) -> None:
        def callback(from_v: int, to_v: int) -> None:
            raise RuntimeError("boom")

        conn = self._conn()
        try:
            migrate(conn, migrations=[migrations.MIGRATIONS[0]])
            v2 = Migration(
                version=2,
                name="test_v2_table",
                sql="CREATE TABLE test_v2_table (id INTEGER PRIMARY KEY);",
            )
            with self.assertRaises(RuntimeError):
                migrate(
                    conn,
                    migrations=[migrations.MIGRATIONS[0], v2],
                    before_apply=callback,
                )
            # v2 must not be applied
            self.assertEqual(current_version(conn), 1)
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='test_v2_table'"
            ).fetchone()
            self.assertIsNone(row)
        finally:
            conn.close()


class TestCurrentVersion(MigrationsTestBase):
    def test_current_version_without_table_is_zero_and_creates_nothing(self) -> None:
        conn = self._conn()
        try:
            self.assertEqual(current_version(conn), 0)
            # Table must not have been created as a side effect
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            self.assertIsNone(row)
        finally:
            conn.close()

    def test_pending_returns_only_unapplied(self) -> None:
        conn = self._conn()
        try:
            self.assertEqual(len(pending(conn)), 2)
            migrate(conn)
            self.assertEqual(pending(conn), [])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
