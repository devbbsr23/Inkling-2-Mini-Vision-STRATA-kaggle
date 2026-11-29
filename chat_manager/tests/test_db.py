import sys
import tempfile
import os
import sqlite3
import threading
import hashlib
import json
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db as db_module
import migrations
import backup as backup_module


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class TestInitAndPragmas(unittest.TestCase):
    def test_init_and_pragmas(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                self.assertEqual(db.journal_mode().lower(), "wal")
                conn = db._conn()
                sync = conn.execute("PRAGMA synchronous").fetchone()[0]
                self.assertEqual(sync, 2)  # FULL
                fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
                self.assertEqual(fk, 1)
                bt = conn.execute("PRAGMA busy_timeout").fetchone()[0]
                self.assertEqual(bt, 5000)
                # wal/shm files exist while open
                self.assertTrue(Path(str(db_path) + "-wal").exists())
                self.assertTrue(Path(str(db_path) + "-shm").exists())
                # schema version
                self.assertEqual(db.schema_version(), 2)
                # db_id exists
                stats = db.stats()
                self.assertIsNotNone(stats["db_id"])
                self.assertEqual(len(stats["db_id"]), 32)

    def test_unc_path_refused(self):
        with self.assertRaises(db_module.ChatDBError):
            db_module.ChatDB(Path("\\\\server\\share\\chat.db"))

    def test_wal_files_exist_while_open(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            db = db_module.ChatDB(db_path)
            try:
                db._conn()
                self.assertTrue(Path(str(db_path) + "-wal").exists())
                self.assertTrue(Path(str(db_path) + "-shm").exists())
            finally:
                db.close()


class TestConversations(unittest.TestCase):
    def test_create_get_list_ordering(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c1 = db.create_conversation(title="first")
                c2 = db.create_conversation(title="second")
                c3 = db.create_conversation(title="third")
                # bump activity of c2
                db.append_message(c2["conversation_id"], "user", "hello")
                # pin c3
                db.set_pinned(c3["conversation_id"], True)
                lst = db.list_conversations()
                self.assertEqual(lst[0]["conversation_id"], c3["conversation_id"])  # pinned first
                self.assertEqual(lst[1]["conversation_id"], c2["conversation_id"])  # most recent activity
                self.assertEqual(lst[2]["conversation_id"], c1["conversation_id"])
                self.assertEqual(lst[0]["message_count"], 0)
                self.assertEqual(lst[1]["message_count"], 1)

    def test_archived_hidden_and_include(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c1 = db.create_conversation(title="a")
                c2 = db.create_conversation(title="b")
                db.set_archived(c1["conversation_id"], True)
                lst = db.list_conversations()
                self.assertEqual([c["conversation_id"] for c in lst], [c2["conversation_id"]])
                lst_all = db.list_conversations(include_archived=True)
                self.assertEqual(len(lst_all), 2)
                lst_arch = db.list_conversations(archived_only=True)
                self.assertEqual([c["conversation_id"] for c in lst_arch], [c1["conversation_id"]])

    def test_rename_archive_pin_update(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="orig", system_prompt="sp", settings={"a": 1}, metadata={"m": 2})
                r = db.rename_conversation(c["conversation_id"], "renamed")
                self.assertEqual(r["title"], "renamed")
                self.assertGreaterEqual(r["updated_at"], c["updated_at"])
                u = db.update_conversation(c["conversation_id"], system_prompt="new_sp", settings={"b": 2})
                self.assertEqual(u["system_prompt"], "new_sp")
                self.assertEqual(u["settings"], {"b": 2})
                self.assertEqual(u["metadata"], {"m": 2})
                p = db.set_pinned(c["conversation_id"], True)
                self.assertTrue(p["pinned"])
                a = db.set_archived(c["conversation_id"], True)
                self.assertTrue(a["archived"])
                with self.assertRaises(db_module.NotFoundError):
                    db.rename_conversation("nonexistent", "x")


class TestMessages(unittest.TestCase):
    def test_sequence_ordering_and_unique(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                for i in range(10):
                    db.append_message(c["conversation_id"], "user", f"msg {i}")
                msgs = db.get_messages(c["conversation_id"])
                self.assertEqual([m["sequence_number"] for m in msgs], list(range(1, 11)))
                self.assertEqual(len({m["message_id"] for m in msgs}), 10)

    def test_concurrent_writers_and_readers(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                errors = []
                stop = threading.Event()

                def writer():
                    try:
                        for i in range(25):
                            db.append_message(c["conversation_id"], "user", f"w-{i}")
                    except Exception as e:
                        errors.append(e)

                def reader():
                    try:
                        while not stop.is_set():
                            db.get_messages(c["conversation_id"])
                    except Exception as e:
                        errors.append(e)

                threads = [threading.Thread(target=writer) for _ in range(8)]
                readers = [threading.Thread(target=reader) for _ in range(2)]
                for t in readers: t.start()
                for t in threads: t.start()
                for t in threads: t.join()
                stop.set()
                for t in readers: t.join()
                self.assertEqual(errors, [])
                msgs = db.get_messages(c["conversation_id"])
                self.assertEqual(len(msgs), 200)
                seqs = [m["sequence_number"] for m in msgs]
                self.assertEqual(sorted(seqs), list(range(1, 201)))

    def test_duplicate_request_ids(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                t1, new1 = db.create_turn(c["conversation_id"], "req-1")
                t2, new2 = db.create_turn(c["conversation_id"], "req-1")
                self.assertTrue(new1)
                self.assertFalse(new2)
                self.assertEqual(t1["turn_id"], t2["turn_id"])
                r1 = db.start_turn(c["conversation_id"], "req-2", "hello")
                r2 = db.start_turn(c["conversation_id"], "req-2", "hello")
                self.assertTrue(r1["created"])
                self.assertFalse(r2["created"])
                self.assertEqual(r1["turn"]["turn_id"], r2["turn"]["turn_id"])
                msgs = db.get_messages(c["conversation_id"])
                self.assertEqual(len(msgs), 2)  # user + assistant only

    def test_foreign_key_enforcement(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                with self.assertRaises(db_module.NotFoundError):
                    db.append_message("missing-conv", "user", "x")
                with self.assertRaises(db_module.NotFoundError):
                    db.add_attachment("missing-msg", "a" * 64, "text/plain", "f.txt", 1, "attachments/f.txt")
                conn = db._conn()
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("INSERT INTO messages(message_id, conversation_id, sequence_number, role, content, created_at) VALUES ('m1', 'missing', 1, 'user', 'x', '2026-01-01T00:00:00.000000Z')")

    def test_fts5_search_hostile_and_diacritics(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                db.append_message(c["conversation_id"], "user", "café au lait")
                db.append_message(c["conversation_id"], "assistant", "naïve résumé")
                res = db.search_messages("AND OR \" ( * NEAR")
                self.assertIsInstance(res, list)
                res2 = db.search_messages("café")
                self.assertTrue(any("café" in r["snippet"] or "café" in r["message_id"] for r in res2) or len(res2) >= 1)
                res3 = db.search_messages("naïve")
                self.assertTrue(len(res3) >= 1)
                # archived exclusion
                db.set_archived(c["conversation_id"], True)
                res4 = db.search_messages("café", include_archived=False)
                self.assertEqual(res4, [])

    def test_large_message_storage_and_search(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                big = ("lorem ipsum dolor " * 80_000) + "zebrafish"
                m = db.append_message(c["conversation_id"], "user", big)
                got = db.get_message(m["message_id"])
                self.assertEqual(got["content"], big)
                res = db.search_messages("zebrafish")
                self.assertTrue(any(r["message_id"] == m["message_id"] for r in res))

    def test_transaction_rollback_and_savepoint(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                # outer transaction rollback
                with self.assertRaises(RuntimeError):
                    with db.transaction():
                        db.append_message(c["conversation_id"], "user", "should-rollback")
                        raise RuntimeError("boom")
                self.assertEqual(db.get_messages(c["conversation_id"]), [])
                # nested savepoint: inner failure rolls back only inner part
                with self.assertRaises(RuntimeError):
                    with db.transaction():
                        db.append_message(c["conversation_id"], "user", "outer-ok")
                        with self.assertRaises(RuntimeError):
                            with db.transaction():
                                db.append_message(c["conversation_id"], "user", "inner-fail")
                                raise RuntimeError("inner boom")
                        raise RuntimeError("outer boom")
                # outer rolled back too
                self.assertEqual(db.get_messages(c["conversation_id"]), [])
                # nested savepoint success path
                with db.transaction():
                    db.append_message(c["conversation_id"], "user", "outer-keep")
                    with db.transaction():
                        db.append_message(c["conversation_id"], "user", "inner-keep")
                msgs = db.get_messages(c["conversation_id"])
                self.assertEqual(len(msgs), 2)
                # failure inside start_turn leaves no rows
                with self.assertRaises(Exception):
                    with db.transaction():
                        # simulate failure by calling start_turn with a bad conversation inside a transaction
                        db.start_turn("missing-conv", "req-x", "content")
                msgs = db.get_messages(c["conversation_id"])
                self.assertEqual(len(msgs), 2)

    def test_status_transitions_and_append_to_message(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                m = db.append_message(c["conversation_id"], "assistant", "", status="streaming")
                m2 = db.append_to_message(m["message_id"], content_delta="hello", reasoning_delta="think")
                self.assertEqual(m2["content"], "hello")
                self.assertEqual(m2["reasoning"], "think")
                m3 = db.set_message_status(m["message_id"], "complete")
                self.assertEqual(m3["status"], "complete")
                with self.assertRaises(ValueError):
                    db.set_message_status(m["message_id"], "streaming")  # complete is terminal
                with self.assertRaises(ValueError):
                    db.append_to_message(m["message_id"], content_delta="x")
                # interrupted -> streaming
                m4 = db.append_message(c["conversation_id"], "assistant", "", status="streaming")
                db.set_message_status(m4["message_id"], "interrupted")
                m5 = db.set_message_status(m4["message_id"], "streaming")
                self.assertEqual(m5["status"], "streaming")
                # failed -> streaming
                m6 = db.append_message(c["conversation_id"], "assistant", "", status="streaming")
                db.set_message_status(m6["message_id"], "failed")
                m7 = db.set_message_status(m6["message_id"], "streaming")
                self.assertEqual(m7["status"], "streaming")
                # illegal: complete -> anything
                with self.assertRaises(ValueError):
                    db.set_message_status(m3["message_id"], "failed")

    def test_complete_message_immutability_and_no_delete(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                m = db.append_message(c["conversation_id"], "user", "immutable")
                conn = db._conn()
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE messages SET content='changed' WHERE message_id=?", (m["message_id"],))
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("DELETE FROM messages WHERE message_id=?", (m["message_id"],))
                # non-complete message can be updated
                m2 = db.append_message(c["conversation_id"], "assistant", "", status="streaming")
                conn.execute("UPDATE messages SET content='updated' WHERE message_id=?", (m2["message_id"],))
                self.assertEqual(db.get_message(m2["message_id"])["content"], "updated")

    def test_mark_interrupted_streams(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                r = db.start_turn(c["conversation_id"], "req-1", "hi")
                # assistant message is streaming, turn is streaming
                res = db.mark_interrupted_streams()
                self.assertEqual(res["messages"], 1)
                self.assertEqual(res["turns"], 1)
                self.assertEqual(db.get_message(r["assistant_message"]["message_id"])["status"], "interrupted")
                self.assertEqual(db.get_turn(r["turn"]["turn_id"])["state"], "interrupted")
                # second call: nothing streaming
                res2 = db.mark_interrupted_streams()
                self.assertEqual(res2["messages"], 0)
                self.assertEqual(res2["turns"], 0)

    def test_attachment_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                m = db.append_message(c["conversation_id"], "user", "with attachment")
                a = db.add_attachment(m["message_id"], "b" * 64, "image/png", "pic.png", 1234, "attachments/pic.png")
                self.assertEqual(a["filename"], "pic.png")
                self.assertEqual(a["size"], 1234)
                self.assertEqual(a["mime_type"], "image/png")
                lst = db.get_attachments(m["message_id"])
                self.assertEqual(len(lst), 1)
                self.assertEqual(lst[0]["attachment_id"], a["attachment_id"])

    def test_summaries_preserve_originals(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                for i in range(5):
                    db.append_message(c["conversation_id"], "user", f"msg {i}")
                conn = db._conn()
                before = conn.execute("SELECT * FROM messages WHERE conversation_id=? ORDER BY sequence_number", (c["conversation_id"],)).fetchall()
                before_rows = [dict(r) for r in before]
                s = db.add_summary(c["conversation_id"], 1, 3, "summary of 1-3", token_count=10)
                self.assertTrue(s["active"])
                after = conn.execute("SELECT * FROM messages WHERE conversation_id=? ORDER BY sequence_number", (c["conversation_id"],)).fetchall()
                after_rows = [dict(r) for r in after]
                self.assertEqual(before_rows, after_rows)
                lst = db.list_summaries(c["conversation_id"])
                self.assertEqual(len(lst), 1)
                s2 = db.set_summary_active(s["summary_id"], False)
                self.assertFalse(s2["active"])
                lst_active = db.list_summaries(c["conversation_id"], active_only=True)
                self.assertEqual(lst_active, [])
                with self.assertRaises(ValueError):
                    db.add_summary(c["conversation_id"], 3, 2, "bad range")
                with self.assertRaises(ValueError):
                    db.add_summary(c["conversation_id"], 1, 99, "too far")

    def test_integrity_stats_schema_version(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                db.append_message(c["conversation_id"], "user", "hello")
                self.assertEqual(db.integrity_check(), ["ok"])
                self.assertEqual(db.foreign_key_check(), [])
                self.assertEqual(db.schema_version(), 2)
                st = db.stats()
                self.assertEqual(st["counts"]["conversations"], 1)
                self.assertEqual(st["counts"]["messages"], 1)
                self.assertEqual(st["schema_version"], 2)
                self.assertIsNotNone(st["db_id"])
                self.assertGreater(st["file_size"], 0)

    def test_corrupt_db_raises_and_file_unchanged(self):
        # SQLite has no page checksums: only STRUCTURAL damage is detectable on open
        # (bad header, bad page type, truncation). Payload-only bit flips are not detectable.
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            with db_module.ChatDB(db_path) as db:
                c = db.create_conversation(title="t")
                for i in range(200):
                    db.append_message(c["conversation_id"], "user", "hello world %d " % i + "filler " * 50)
                db.checkpoint("TRUNCATE")
            raw = db_path.read_bytes()
            page_size = int.from_bytes(raw[16:18], "big")

            def bad_header(b):
                b[0:16] = b"NOT A DATABASE!!"

            def bad_page_type(b):
                b[page_size * 2] = 0xFF

            def truncated(b):
                del b[len(b) // 2:]

            for name, mutate in (("header", bad_header), ("page_type", bad_page_type), ("truncated", truncated)):
                with self.subTest(case=name):
                    data = bytearray(raw)
                    mutate(data)
                    corrupt_path = Path(td) / f"corrupt_{name}.db"
                    corrupt_path.write_bytes(bytes(data))
                    sha_before = sha256_file(corrupt_path)
                    with self.assertRaises(db_module.DatabaseCorruptError):
                        db_module.ChatDB(corrupt_path)
                    self.assertEqual(sha_before, sha256_file(corrupt_path))
                    self.assertFalse(Path(str(corrupt_path) + "-wal").exists())

    def test_premigrate_backup_not_written_on_newer_db(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chat.db"
            backup_dir = Path(td) / "backups"
            # create a db one version NEWER than the code (code is at 2) using an extra migration
            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL, checksum TEXT NOT NULL)")
            # apply migration 1 via migrations module
            migrations.migrate(conn)
            # now apply a fake v2 migration
            v2_sql = "CREATE TABLE extra_v2 (id INTEGER PRIMARY KEY);"
            import hashlib
            checksum = hashlib.sha256(v2_sql.replace("\\r\\n", "\\n").encode("utf-8")).hexdigest()
            conn.execute("INSERT INTO schema_migrations(version, name, applied_at, checksum) VALUES (3, 'v3', '2026-01-01T00:00:00.000000Z', ?)", (checksum,))
            conn.execute("CREATE TABLE extra_v2 (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()
            # now open with ChatDB (code at v1) -> SchemaVersionError, no backup
            with self.assertRaises(migrations.SchemaVersionError):
                db_module.ChatDB(db_path, backup_dir=backup_dir)
            self.assertFalse(backup_dir.exists() and any(backup_dir.iterdir()))


if __name__ == "__main__":
    unittest.main()
