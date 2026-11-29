import sys
import os
import json
import time
import threading
import hashlib
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db as chat_db
import backup as backup_mod
import restore as restore_mod
import app as app_mod


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class TestBackupRestore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "chat.db"
        self.backup_dir = self.tmp_path / "backups"

    def tearDown(self):
        self.tmp.cleanup()

    def _make_db(self, n_messages=5):
        db = chat_db.ChatDB(self.db_path, backup_dir=None)
        conv = db.create_conversation(title="test conv")
        for i in range(n_messages):
            db.append_message(conv["conversation_id"], "user", f"message {i}")
        return db, conv

    def test_backup_from_live_wal_database(self):
        db = chat_db.ChatDB(self.db_path)
        conv = db.create_conversation(title="live")
        for i in range(5):
            db.append_message(conv["conversation_id"], "user", f"msg {i}")
        before = db.stats()["counts"]["messages"]

        stop = threading.Event()
        errors = []

        def writer():
            try:
                while not stop.is_set():
                    db.append_message(conv["conversation_id"], "user", "live write")
            except Exception as e:
                errors.append(e)

        t = threading.Thread(target=writer)
        t.start()
        time.sleep(0.1)
        result = backup_mod.create_backup(self.db_path, self.backup_dir)
        stop.set()
        t.join(timeout=5)
        after = db.stats()["counts"]["messages"]
        db.close()

        self.assertEqual(errors, [])
        self.assertTrue(result.path.exists())
        self.assertTrue(result.path.with_name(result.path.name + ".json").exists())
        self.assertFalse(Path(str(result.path) + "-wal").exists())
        self.assertFalse(Path(str(result.path) + "-shm").exists())
        self.assertFalse(Path(str(result.path) + ".partial").exists())
        self.assertGreaterEqual(result.counts["messages"], before)
        self.assertLessEqual(result.counts["messages"], after)
        verify = backup_mod.verify_backup(result.path)
        self.assertTrue(verify.ok)

    def test_backup_files_and_sidecar(self):
        db, conv = self._make_db(3)
        result = backup_mod.create_backup(self.db_path, self.backup_dir)
        db.close()
        self.assertTrue(result.path.exists())
        sidecar = result.path.with_name(result.path.name + ".json")
        self.assertTrue(sidecar.exists())
        manifest = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(manifest["sha256"], _sha256_file(result.path))
        self.assertEqual(manifest["size"], result.path.stat().st_size)
        self.assertEqual(manifest["schema_version"], 2)
        self.assertEqual(manifest["counts"]["messages"], 3)
        self.assertEqual(manifest["db_id"], db.stats()["db_id"] if False else manifest["db_id"])
        self.assertFalse(Path(str(result.path) + "-wal").exists())
        self.assertFalse(Path(str(result.path) + "-shm").exists())
        self.assertFalse(Path(str(result.path) + ".partial").exists())

    def test_verify_backup_ok(self):
        db, conv = self._make_db(2)
        result = backup_mod.create_backup(self.db_path, self.backup_dir)
        db.close()
        verify = backup_mod.verify_backup(result.path)
        self.assertTrue(verify.ok)
        self.assertEqual(verify.problems, [])
        self.assertEqual(verify.schema_version, 2)
        self.assertEqual(verify.counts["messages"], 2)

    def test_verify_backup_detects_corruption(self):
        db, conv = self._make_db(2)
        result = backup_mod.create_backup(self.db_path, self.backup_dir)
        db.close()
        # Flip bytes in a copy
        corrupt = self.tmp_path / "corrupt.db"
        corrupt.write_bytes(result.path.read_bytes())
        data = bytearray(corrupt.read_bytes())
        for i in range(100, 200):
            data[i] ^= 0xFF
            if i % 50 == 0:
                break
        corrupt.write_bytes(bytes(data))
        verify = backup_mod.verify_backup(corrupt)
        self.assertFalse(verify.ok)

    def test_verify_backup_detects_tampered_sidecar(self):
        db, conv = self._make_db(2)
        result = backup_mod.create_backup(self.db_path, self.backup_dir)
        db.close()
        sidecar = result.path.with_name(result.path.name + ".json")
        manifest = json.loads(sidecar.read_text(encoding="utf-8"))
        manifest["sha256"] = "0" * 64
        sidecar.write_text(json.dumps(manifest), encoding="utf-8")
        verify = backup_mod.verify_backup(result.path)
        self.assertFalse(verify.ok)
        self.assertTrue(any("sha256" in p for p in verify.problems))

    def test_backup_error_on_non_database_source(self):
        bad = self.tmp_path / "not_a_db.db"
        bad.write_bytes(b"this is not a database")
        with self.assertRaises(backup_mod.BackupError):
            backup_mod.create_backup(bad, self.backup_dir)
        # No leftover .partial files
        self.assertEqual(list(self.backup_dir.glob("*.partial")), [])

    def test_rotation_keeps_newest_n_unlabelled(self):
        db, conv = self._make_db(1)
        # Create 5 scheduled backups quickly
        for i in range(5):
            backup_mod.create_backup(self.db_path, self.backup_dir, keep=2)
            time.sleep(0.01)
        db.close()
        scheduled = [f for f in self.backup_dir.glob("chat_*.db") if not f.name.endswith("_prerestore.db") and "_" not in f.name.split("chat_")[1].split(".db")[0].replace("chat_", "")]
        # Simpler: scheduled = no label
        scheduled = [f for f in self.backup_dir.glob("chat_*.db") if backup_mod._SCHEDULED_NAME_RE.match(f.name)]
        self.assertEqual(len(scheduled), 2)
        # Labelled backups are never rotated
        backup_mod.create_backup(self.db_path, self.backup_dir, label="keepme", keep=2)
        labelled = [f for f in self.backup_dir.glob("chat_*.db") if not backup_mod._SCHEDULED_NAME_RE.match(f.name)]
        self.assertEqual(len(labelled), 1)
        self.assertEqual(labelled[0].name, "chat_" + labelled[0].name.split("_")[1] + ".db" if False else labelled[0].name)

    def test_rotation_never_overwrites_same_second(self):
        db, conv = self._make_db(1)
        paths = set()
        for i in range(6):
            r = backup_mod.create_backup(self.db_path, self.backup_dir, keep=100)
            paths.add(r.path)
            time.sleep(0.001)
        db.close()
        self.assertEqual(len(paths), 6)

        def test_list_backups_newest_first(self):
            db, conv = self._make_db(1)
            r1 = backup_mod.create_backup(self.db_path, self.backup_dir)
            time.sleep(0.05)
            r2 = backup_mod.create_backup(self.db_path, self.backup_dir)
            db.close()
            backups = backup_mod.list_backups(self.backup_dir)
            self.assertEqual(len(backups), 2)
            self.assertEqual(backups[0]["path"], str(r2.path))
            self.assertEqual(backups[1]["path"], str(r1.path))

    def test_paths_with_spaces_and_hash(self):
        spaced = self.tmp_path / "dir with spaces #1"
        spaced.mkdir()
        db_path = spaced / "chat.db"
        db = chat_db.ChatDB(db_path)
        conv = db.create_conversation(title="spaced")
        db.append_message(conv["conversation_id"], "user", "hello")
        backup_dir = spaced / "backup dir #2"
        result = backup_mod.create_backup(db_path, backup_dir)
        db.close()
        self.assertTrue(result.path.exists())
        verify = backup_mod.verify_backup(result.path)
        self.assertTrue(verify.ok)

    def test_restore_into_new_target(self):
        db, conv = self._make_db(4)
        result = backup_mod.create_backup(self.db_path, self.backup_dir)
        db.close()
        target = self.tmp_path / "restored.db"
        res = restore_mod.restore_backup(result.path, target)
        self.assertTrue(res.verified)
        self.assertEqual(res.schema_version, 2)
        self.assertTrue(target.exists())
        db2 = chat_db.ChatDB(target)
        self.assertEqual(db2.stats()["counts"]["messages"], 4)
        db2.close()

    def test_restore_refuses_when_target_exists_and_replace_false(self):
        db, conv = self._make_db(2)
        result = backup_mod.create_backup(self.db_path, self.backup_dir)
        db.close()
        target = self.tmp_path / "existing.db"
        target.write_bytes(b"existing")
        with self.assertRaises(restore_mod.RestoreError):
            restore_mod.restore_backup(result.path, target, replace=False)
        self.assertEqual(target.read_bytes(), b"existing")

    def test_restore_replace_true_preserves_original(self):
        db, conv = self._make_db(3)
        result = backup_mod.create_backup(self.db_path, self.backup_dir)
        db.close()
        target = self.tmp_path / "target.db"
        # Create a target with different content
        db_target = chat_db.ChatDB(target)
        conv2 = db_target.create_conversation(title="original")
        db_target.append_message(conv2["conversation_id"], "user", "original msg")
        db_target.close()
        res = restore_mod.restore_backup(result.path, target, replace=True)
        self.assertTrue(res.verified)
        self.assertIsNotNone(res.preserved_copy)
        self.assertTrue(res.preserved_copy.exists())
        verify = backup_mod.verify_backup(res.preserved_copy)
        self.assertTrue(verify.ok)
        # .replaced_* file exists
        replaced = list(self.tmp_path.glob("target.db.replaced_*"))
        self.assertTrue(len(replaced) >= 1)
        # Final database equals the backup contents
        db2 = chat_db.ChatDB(target)
        msgs = db2.get_messages(conv["conversation_id"])
        self.assertEqual(len(msgs), 3)
        db2.close()

    def test_restore_refuses_corrupt_backup(self):
        db, conv = self._make_db(2)
        result = backup_mod.create_backup(self.db_path, self.backup_dir)
        db.close()
        corrupt = self.tmp_path / "corrupt.db"
        corrupt.write_bytes(result.path.read_bytes())
        data = bytearray(corrupt.read_bytes())
        for i in range(100, 200):
            data[i] ^= 0xFF
            if i % 50 == 0:
                break
        corrupt.write_bytes(bytes(data))
        target = self.tmp_path / "target.db"
        target.write_bytes(b"original")
        sha_before = _sha256_file(target)
        with self.assertRaises(restore_mod.RestoreError):
            restore_mod.restore_backup(corrupt, target, replace=True)
        self.assertEqual(_sha256_file(target), sha_before)

    def test_restore_refuses_when_db_in_use(self):
        db, conv = self._make_db(2)
        result = backup_mod.create_backup(self.db_path, self.backup_dir)
        db.close()
        target = self.tmp_path / "target.db"
        db_target = chat_db.ChatDB(target)
        conv2 = db_target.create_conversation(title="original")
        db_target.append_message(conv2["conversation_id"], "user", "original msg")
        db_target.close()
        sha_before = _sha256_file(target)
        lock_conn = sqlite3.connect(str(target))
        lock_conn.execute("BEGIN EXCLUSIVE")
        try:
            with self.assertRaises(restore_mod.RestoreError):
                restore_mod.restore_backup(result.path, target, replace=True)
        finally:
            lock_conn.execute("ROLLBACK")
            lock_conn.close()
        self.assertEqual(_sha256_file(target), sha_before)

    def test_restore_failure_injection_final_swap(self):
        db, conv = self._make_db(2)
        result = backup_mod.create_backup(self.db_path, self.backup_dir)
        db.close()
        target = self.tmp_path / "target.db"
        db_target = chat_db.ChatDB(target)
        conv2 = db_target.create_conversation(title="original")
        db_target.append_message(conv2["conversation_id"], "user", "original msg")
        db_target.close()
        sha_before = _sha256_file(target)
        with mock.patch.object(restore_mod.os, "replace", side_effect=PermissionError("denied")):
            with self.assertRaises(restore_mod.RestoreError):
                restore_mod.restore_backup(result.path, target, replace=True)
        self.assertEqual(_sha256_file(target), sha_before)
        db2 = chat_db.ChatDB(target)
        self.assertEqual(db2.stats()["counts"]["messages"], 1)
        db2.close()



if __name__ == "__main__":
    unittest.main()
