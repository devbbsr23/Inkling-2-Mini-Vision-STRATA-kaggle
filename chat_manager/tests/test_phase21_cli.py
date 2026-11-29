"""Phase 2.1 regression tests: CLI safety (read-only commands never create/migrate a database; connections are released).
Every command runs in a subprocess against a temp directory; the live database is never touched."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent / "app.py"
sys.path.insert(0, str(HERE.parent))

import db  # noqa: E402
import migrations  # noqa: E402


def run(data_dir, *args, timeout=60):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, "-B", "-I", "-X", "utf8", str(APP), "--data-dir", str(data_dir), *args],
                       capture_output=True, text=True, encoding="utf-8", env=env, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


class TestMissingDatabase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)

    def test_read_only_commands_error_clearly_and_create_nothing(self):
        missing = self.root / "does" / "not" / "exist"
        for args in (("status",), ("list",), ("search", "x"), ("fts-check",), ("reindex",), ("backup",)):
            rc, out, err = run(missing, *args)
            self.assertNotEqual(rc, 0, f"{args} must fail when the database is missing")
            self.assertIn("does not exist", (out + err).lower(), f"{args}: unclear error: {err!r}")
            self.assertFalse(missing.exists(), f"{args} created the data directory")

    def test_existing_empty_directory_gets_no_database_from_read_commands(self):
        empty = self.root / "empty"
        empty.mkdir()
        for args in (("status",), ("list",), ("search", "x"), ("fts-check",)):
            rc, _, _ = run(empty, *args)
            self.assertNotEqual(rc, 0)
        self.assertEqual(list(empty.iterdir()), [], "a read-only command left files behind")

    def test_init_still_creates_the_database(self):
        rc, out, err = run(self.root / "new", "init")
        self.assertEqual(rc, 0, err)
        self.assertTrue((self.root / "new" / "chat.db").exists())
        rc, out, err = run(self.root / "new", "status")
        self.assertEqual(rc, 0, err)
        self.assertIn("schema_version: 2", out)
        self.assertIn("integrity_check: ok", out)
        self.assertIn("fts_integrity: ok", out)

    def test_status_does_not_migrate_an_old_v1_database_but_init_does_with_backup(self):
        d = self.root / "old"
        d.mkdir()
        conn = sqlite3.connect(str(d / "chat.db"), isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        migrations.migrate(conn, migrations=[migrations.MIGRATIONS[0]])
        conn.close()
        rc, out, err = run(d, "status")
        self.assertNotEqual(rc, 0)
        self.assertIn("run 'init'", out + err, "status must refuse an old database and say how to migrate it")
        c = sqlite3.connect(f"file:{(d / 'chat.db').as_posix()}?mode=ro", uri=True)
        self.assertEqual(c.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0], 1)
        c.close()
        rc, out, err = run(d, "init")
        self.assertEqual(rc, 0, err)
        self.assertIn("schema_version: 2", out)
        self.assertEqual(len(list((d / "backups").glob("*premigrate_v1*.db"))), 1, "init must back up before migrating")


class TestWorkingCommands(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name) / "data"
        self.assertEqual(run(self.dir, "init")[0], 0)
        with db.ChatDB(self.dir / "chat.db") as c:
            cid = c.create_conversation(title="Hello")["conversation_id"]
            for i in range(3):
                c.append_message(cid, "user", f"findable needle {i}")

    def test_list_and_search(self):
        rc, out, _ = run(self.dir, "list")
        self.assertEqual(rc, 0)
        self.assertIn("Hello", out)
        rc, out, _ = run(self.dir, "search", "needle")
        self.assertEqual(rc, 0)
        self.assertEqual(out.count("snippet:"), 3)

    def test_fts_check_detects_damage_and_reindex_repairs(self):
        with db.ChatDB(self.dir / "chat.db") as c:
            c._conn().execute("INSERT INTO messages_fts(messages_fts) VALUES('delete-all')")
        rc, out, err = run(self.dir, "fts-check")
        self.assertEqual(rc, 2, out + err)
        self.assertIn("DAMAGED", err)
        rc, out, err = run(self.dir, "status")
        self.assertEqual(rc, 2, "status must flag a damaged index")
        rc, out, err = run(self.dir, "backup")
        self.assertNotEqual(rc, 0, "a backup of a damaged index must be refused by default")
        rc, out, err = run(self.dir, "reindex")
        self.assertEqual(rc, 0, err)
        self.assertIn("3 messages indexed", out)
        self.assertEqual(run(self.dir, "fts-check")[0], 0)
        self.assertEqual(run(self.dir, "backup")[0], 0)

    def test_backup_verify_restore_roundtrip(self):
        rc, out, err = run(self.dir, "backup")
        self.assertEqual(rc, 0, err)
        files = sorted((self.dir / "backups").glob("chat_*.db"))
        self.assertGreaterEqual(len(files), 1)
        rc, out, err = run(self.dir, "verify", str(files[-1]))
        self.assertEqual(rc, 0, err)
        other = Path(self._td.name) / "restored"
        rc, out, err = run(other, "restore", str(files[-1]))
        self.assertEqual(rc, 0, err)
        rc, out, err = run(other, "status")
        self.assertEqual(rc, 0, err)
        self.assertIn("messages: 3", out)

    def test_restore_cli_refuses_stale_wal_in_target(self):
        rc, _, err = run(self.dir, "backup")
        self.assertEqual(rc, 0, err)
        bk = sorted((self.dir / "backups").glob("chat_*.db"))[-1]
        target = Path(self._td.name) / "t"
        target.mkdir()
        (target / "chat.db-wal").write_bytes(b"stale")
        rc, out, err = run(target, "restore", str(bk))
        self.assertNotEqual(rc, 0)
        self.assertIn("-wal", out + err)
        self.assertFalse((target / "chat.db").exists())

    def test_commands_release_all_files_so_the_directory_can_be_removed(self):
        for args in (("status",), ("list",), ("search", "needle"), ("fts-check",), ("backup",)):
            self.assertIn(run(self.dir, *args)[0], (0, 2))
        # On Windows an open handle makes this fail with PermissionError.
        import shutil
        copy = Path(self._td.name) / "removable"
        shutil.copytree(self.dir, copy)
        run(copy, "status")
        run(copy, "list")
        shutil.rmtree(copy)
        self.assertFalse(copy.exists())


if __name__ == "__main__":
    unittest.main()
