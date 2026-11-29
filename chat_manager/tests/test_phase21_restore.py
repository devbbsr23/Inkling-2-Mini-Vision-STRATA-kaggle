"""Phase 2.1 regression tests: restore safety (stale WAL/SHM), rollback, backup/restore of a damaged search index.
Temp dirs only; the live database is never touched."""
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import backup  # noqa: E402
import db  # noqa: E402
import restore  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.td = Path(self._td.name)

    def make_source(self, name="src", marker="zebra"):
        d = self.td / name
        d.mkdir(parents=True, exist_ok=True)
        path = d / "chat.db"
        with db.ChatDB(path) as c:
            cid = c.create_conversation(title="Source")["conversation_id"]
            for i in range(5):
                c.append_message(cid, "user", marker if i == 2 else f"message {i}")
        b = backup.create_backup(path, self.td / (name + "_bk"))
        return path, b.path

    def make_stale_wal_and_shm(self):
        """A REAL stale WAL/SHM: another database with committed-but-uncheckpointed frames, copied while still open."""
        other = self.td / "other"
        other.mkdir()
        p = other / "chat.db"
        with db.ChatDB(p):
            pass
        raw = sqlite3.connect(str(p), isolation_level=None)
        raw.execute("PRAGMA journal_mode=WAL")
        raw.execute("PRAGMA wal_autocheckpoint=0")
        raw.execute("INSERT INTO conversations(conversation_id,title,system_prompt,settings_json,metadata,created_at,updated_at,last_message_at,pinned,archived) "
                    "VALUES('STALE-ID','STALE CONVERSATION','','{}','{}','2020-01-01T00:00:00.000000Z','2020-01-01T00:00:00.000000Z','2020-01-01T00:00:00.000000Z',0,0)")
        wal, shm = Path(str(p) + "-wal"), Path(str(p) + "-shm")
        self.assertGreater(wal.stat().st_size, 0, "test fixture must produce a non-empty WAL")
        sw, ss = self.td / "stale.wal", self.td / "stale.shm"
        shutil.copyfile(wal, sw)
        shutil.copyfile(shm, ss)
        raw.close()
        return sw, ss

    def titles(self, path):
        c = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
        try:
            return [r[0] for r in c.execute("SELECT title FROM conversations")]
        finally:
            c.close()


class TestStaleSidecars(Base):
    def test_stale_wal_next_to_new_target_is_refused_not_replayed(self):
        _, bk = self.make_source()
        sw, _ = self.make_stale_wal_and_shm()
        target = self.td / "new" / "chat.db"
        target.parent.mkdir()
        shutil.copyfile(sw, str(target) + "-wal")
        before = Path(str(target) + "-wal").read_bytes()
        with self.assertRaises(restore.RestoreError) as cm:
            restore.restore_backup(bk, target)
        self.assertIn("-wal", str(cm.exception))
        self.assertFalse(target.exists(), "no database may be created when a stale WAL is present")
        self.assertEqual(Path(str(target) + "-wal").read_bytes(), before, "the stale WAL must be left untouched, not deleted")

    def test_stale_shm_next_to_new_target_is_refused(self):
        _, bk = self.make_source()
        _, ss = self.make_stale_wal_and_shm()
        target = self.td / "new" / "chat.db"
        target.parent.mkdir()
        shutil.copyfile(ss, str(target) + "-shm")
        with self.assertRaises(restore.RestoreError) as cm:
            restore.restore_backup(bk, target)
        self.assertIn("-shm", str(cm.exception))
        self.assertFalse(target.exists())
        self.assertTrue(Path(str(target) + "-shm").exists())

    def test_journal_and_leftover_restoring_file_are_refused(self):
        _, bk = self.make_source()
        for suffix in ("-journal", ".restoring"):
            target = self.td / ("t" + suffix.strip(".-")) / "chat.db"
            target.parent.mkdir()
            Path(str(target) + suffix).write_bytes(b"junk")
            with self.assertRaises(restore.RestoreError):
                restore.restore_backup(bk, target)
            self.assertFalse(target.exists())
            self.assertEqual(Path(str(target) + suffix).read_bytes(), b"junk")

    def test_the_audit_attack_cannot_inject_foreign_data(self):
        """Before the fix: restore reported success and the opened database showed the stale WAL's conversation."""
        _, bk = self.make_source()
        sw, ss = self.make_stale_wal_and_shm()
        target = self.td / "new" / "chat.db"
        target.parent.mkdir()
        shutil.copyfile(sw, str(target) + "-wal")
        shutil.copyfile(ss, str(target) + "-shm")
        with self.assertRaises(restore.RestoreError):
            restore.restore_backup(bk, target)
        self.assertFalse(target.exists())
        # after the operator clears the stray files, the restore is clean and shows ONLY the backup's data
        Path(str(target) + "-wal").unlink()
        Path(str(target) + "-shm").unlink()
        res = restore.restore_backup(bk, target)
        self.assertTrue(res.verified)
        self.assertEqual(self.titles(target), ["Source"])
        self.assertNotIn("STALE CONVERSATION", self.titles(target))

    def test_clean_restore_content_leaves_no_sidecars_and_is_fully_valid(self):
        src, bk = self.make_source()
        target = self.td / "new" / "chat.db"
        res = restore.restore_backup(bk, target)
        self.assertTrue(res.verified)
        self.assertEqual(res.schema_version, 2)
        self.assertEqual(res.counts["messages"], 5)
        self.assertEqual([p.name for p in target.parent.iterdir()], ["chat.db"])
        with db.ChatDB(target) as c:
            self.assertEqual(c.integrity_check(), ["ok"])
            self.assertEqual(c.foreign_key_check(), [])
            self.assertEqual(c.fts_integrity(), [])
            self.assertEqual(len(c.search_messages("zebra")), 1)
            c.append_message(c.list_conversations()[0]["conversation_id"], "user", "writable after restore")


class TestReplace(Base):
    def test_replace_requires_the_flag_and_changes_nothing_without_it(self):
        src, bk = self.make_source()
        before = src.read_bytes()
        with self.assertRaises(restore.RestoreError):
            restore.restore_backup(bk, src)  # same file
        other, _ = self.make_source("other", marker="other-marker")
        snapshot = other.read_bytes()
        with self.assertRaises(restore.RestoreError):
            restore.restore_backup(bk, other)
        self.assertEqual(other.read_bytes(), snapshot)
        self.assertEqual(src.read_bytes(), before)

    def test_replace_preserves_original_verified_and_keeps_renamed_files(self):
        _, bk = self.make_source("a", marker="from-backup")
        cur, _ = self.make_source("cur", marker="current-live")
        pdir = self.td / "pre"
        res = restore.restore_backup(bk, cur, replace=True, preserve_dir=pdir)
        self.assertTrue(res.verified)
        self.assertIsNotNone(res.preserved_copy)
        self.assertTrue(backup.verify_backup(res.preserved_copy).ok)
        with db.ChatDB(res.preserved_copy, check_on_open=False, create=False, migrate=False) as c:
            self.assertEqual(len(c.search_messages("current-live")), 1)
        with db.ChatDB(cur) as c:
            self.assertEqual(len(c.search_messages("from-backup")), 1)
            self.assertEqual(len(c.search_messages("current-live")), 0)
        self.assertTrue(res.kept_originals and all(Path(p).exists() for p in res.kept_originals), "originals are kept, never deleted")

    def test_replace_ignores_stale_wal_next_to_existing_target_and_never_replays_it(self):
        _, bk = self.make_source("a", marker="from-backup")
        cur, _ = self.make_source("cur", marker="current-live")
        res = restore.restore_backup(bk, cur, replace=True, preserve_dir=self.td / "pre")
        self.assertEqual(self.titles(cur), ["Source"])
        self.assertTrue(res.verified)

    def test_final_verification_failure_rolls_back_to_the_original(self):
        _, bk = self.make_source("a", marker="from-backup")
        cur, _ = self.make_source("cur", marker="current-live")
        with mock.patch.object(restore, "_check_installed", side_effect=[(True, 2, {}), restore.RestoreError("injected final failure")]):
            with self.assertRaises(restore.RestoreError) as cm:
                restore.restore_backup(bk, cur, replace=True, preserve_dir=self.td / "pre")
        self.assertIn("originals restored", str(cm.exception))
        with db.ChatDB(cur) as c:
            self.assertEqual(len(c.search_messages("current-live")), 1, "the original database must be back in place")
            self.assertEqual(c.integrity_check(), ["ok"])
        self.assertTrue(any(".failed_" in p.name for p in cur.parent.iterdir()), "the failed copy is kept for inspection")

    def test_replace_over_a_corrupt_database_keeps_the_corrupt_original(self):
        _, bk = self.make_source("a", marker="from-backup")
        cur = self.td / "cur" / "chat.db"
        cur.parent.mkdir()
        cur.write_bytes(b"this is not a sqlite database" * 200)
        res = restore.restore_backup(bk, cur, replace=True, preserve_dir=self.td / "pre")
        self.assertTrue(res.verified)
        self.assertEqual(self.titles(cur), ["Source"])
        self.assertTrue(any(p.name.startswith("chat.db.replaced_") for p in cur.parent.iterdir()), "the corrupt original must be kept")

    def test_database_in_use_is_reported_and_left_alone(self):
        _, bk = self.make_source("a", marker="from-backup")
        cur, _ = self.make_source("cur", marker="current-live")
        holder = sqlite3.connect(str(cur), isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN EXCLUSIVE")
        with self.assertRaises(restore.RestoreError) as cm:
            restore.restore_backup(bk, cur, replace=True, preserve_dir=self.td / "pre")
        self.assertIn("in use", str(cm.exception))
        holder.execute("ROLLBACK")
        holder.close()
        with db.ChatDB(cur) as c:
            self.assertEqual(len(c.search_messages("current-live")), 1)


class TestDamagedIndexBackups(Base):
    def test_restore_refuses_a_backup_whose_index_is_damaged(self):
        src, _ = self.make_source()
        with db.ChatDB(src) as c:
            c._conn().execute("INSERT INTO messages_fts(messages_fts) VALUES('delete-all')")
        res = backup.create_backup(src, self.td / "damaged_bk", allow_damaged_index=True)
        with self.assertRaises(restore.RestoreError):
            restore.restore_backup(res.path, self.td / "new" / "chat.db")
        self.assertFalse((self.td / "new" / "chat.db").exists())

    def test_verify_does_not_modify_the_backup_file(self):
        _, bk = self.make_source()
        before = bk.read_bytes()
        self.assertTrue(backup.verify_backup(bk).ok)
        self.assertEqual(bk.read_bytes(), before)
        self.assertFalse(Path(str(bk) + "-wal").exists() and Path(str(bk) + "-wal").stat().st_size > 0)

    def test_backup_roundtrip_of_live_wal_content(self):
        src = self.td / "live" / "chat.db"
        c = db.ChatDB(src)
        self.addCleanup(c.close)
        cid = c.create_conversation(title="live")["conversation_id"]
        for i in range(40):
            c.append_message(cid, "user", f"wal content {i} café 日本語 🙂")
        self.assertGreater(Path(str(src) + "-wal").stat().st_size, 0)
        b = backup.create_backup(src, self.td / "bk")  # taken while the WAL still holds the data
        res = restore.restore_backup(b.path, self.td / "out" / "chat.db")
        self.assertEqual(res.counts["messages"], 40)
        with db.ChatDB(self.td / "out" / "chat.db") as r:
            self.assertEqual(len(r.search_messages("café", limit=100)), 40)
            self.assertEqual(r.fts_integrity(), [])


if __name__ == "__main__":
    unittest.main()
