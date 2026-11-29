"""Phase 2.1 regression tests for the audit findings (db side). Temp dirs only; the live database is never touched."""
import hashlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import backup as backup_mod  # noqa: E402
import db as db_module  # noqa: E402
import migrations  # noqa: E402
from db import ArchivedConversationError, ChatDB, RequestConflictError  # noqa: E402

SHA = "a" * 64


def _make_v1_database(path: Path) -> None:
    """Build a genuine version-1 database (the buggy 'TEXT PK' attachments table included)."""
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    migrations.migrate(conn, migrations=[migrations.MIGRATIONS[0]])
    conn.execute("INSERT INTO app_meta(key,value) VALUES('db_id','legacy-db')")
    conn.execute("INSERT INTO conversations(conversation_id,title,system_prompt,settings_json,metadata,created_at,updated_at,last_message_at,pinned,archived) "
                 "VALUES('c1','old chat','sys','{}','{}','2026-01-01T00:00:00.000000Z','2026-01-01T00:00:00.000000Z','2026-01-01T00:00:00.000000Z',0,0)")
    for seq, (role, text) in enumerate([("user", "hello legacy"), ("assistant", "legacy reply needle")], 1):
        conn.execute("INSERT INTO messages(message_id,conversation_id,sequence_number,role,content,status,metadata,created_at) "
                     "VALUES(?,?,?,?,?,'complete','{}','2026-01-01T00:00:00.000000Z')", (f"m{seq}", "c1", seq, role, text))
    conn.execute("INSERT INTO attachments(attachment_id,message_id,sha256,mime_type,filename,size,storage_path,created_at) "
                 "VALUES('att-1','m1',?, 'text/plain','a.txt',3,'x/a.txt','2026-01-01T00:00:00.000000Z')", (SHA,))
    conn.close()


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.path = self.dir / "chat.db"

    def new_db(self, **kw):
        d = ChatDB(self.path, **kw)
        self.addCleanup(d.close)
        return d


class TestMigrationV2(TempDirCase):
    def test_v1_checksum_and_source_unchanged(self):
        sql = (Path(__file__).resolve().parent.parent / "schema.sql").read_bytes()
        self.assertEqual(hashlib.sha256(sql).hexdigest(), "3a7b17d312845e7aa6edaa8186b72116adcfcc0a8a669db546ac7058e2516831")
        self.assertEqual([m.version for m in migrations.MIGRATIONS], [1, 2])

    def test_v1_database_migrates_to_v2_preserving_data(self):
        _make_v1_database(self.path)
        d = self.new_db(backup_dir=self.dir / "bk")
        self.assertEqual(d.schema_version(), 2)
        self.assertEqual([m["content"] for m in d.get_messages("c1")], ["hello legacy", "legacy reply needle"])
        self.assertEqual(d.get_attachment("att-1")["filename"], "a.txt")
        self.assertEqual(d.integrity_check(), ["ok"])
        self.assertEqual(d.foreign_key_check(), [])
        self.assertEqual(len(d.search_messages("needle")), 1)
        self.assertEqual(d.fts_integrity(), [])

    def test_migration_takes_a_verified_backup_first(self):
        _make_v1_database(self.path)
        bk = self.dir / "bk"
        self.new_db(backup_dir=bk)
        files = sorted(bk.glob("*.db"))
        self.assertEqual(len(files), 1)
        self.assertIn("premigrate_v1", files[0].name)
        res = backup_mod.verify_backup(files[0])
        self.assertTrue(res.ok, res.problems)
        self.assertEqual(res.schema_version, 1)  # the backup is the v1 state, taken BEFORE the migration
        self.assertEqual(res.counts["messages"], 2)

    def test_attachment_id_is_a_real_primary_key(self):
        d = self.new_db()
        info = {r[1]: r for r in d._conn().execute("PRAGMA table_info(attachments)")}
        self.assertEqual(info["attachment_id"][5], 1, "attachment_id must be the primary key")
        self.assertEqual(info["attachment_id"][3], 1, "attachment_id must be NOT NULL")

    def test_duplicate_and_null_attachment_ids_rejected(self):
        d = self.new_db()
        cid = d.create_conversation(title="t")["conversation_id"]
        m = d.append_message(cid, "user", "x")
        d.add_attachment(m["message_id"], SHA, "text/plain", "a", 1, "p", attachment_id="dup")
        with self.assertRaises(sqlite3.IntegrityError):
            d.add_attachment(m["message_id"], SHA, "text/plain", "b", 1, "p2", attachment_id="dup")
        with self.assertRaises(sqlite3.IntegrityError):
            d._conn().execute("INSERT INTO attachments(attachment_id,message_id,sha256,mime_type,filename,size,storage_path,created_at) "
                              "VALUES(NULL,?,?,'a','b',1,'p','2026-01-01T00:00:00Z')", (m["message_id"], SHA))
        self.assertEqual(len(d.get_attachments(m["message_id"])), 1)

    def test_attachment_foreign_keys_still_enforced(self):
        d = self.new_db()
        with self.assertRaises(db_module.NotFoundError):  # API layer
            d.add_attachment("no-such-message", SHA, "text/plain", "a", 1, "p")
        with self.assertRaises(sqlite3.IntegrityError):  # schema layer (foreign key)
            d._conn().execute("INSERT INTO attachments(attachment_id,message_id,sha256,mime_type,filename,size,storage_path,created_at) "
                              "VALUES('fk1','no-such-message',?,'a','b',1,'p','2026-01-01T00:00:00Z')", (SHA,))
        cid = d.create_conversation(title="t")["conversation_id"]
        m = d.append_message(cid, "user", "x")
        d.add_attachment(m["message_id"], SHA, "text/plain", "a", 1, "p")
        with self.assertRaises(sqlite3.DatabaseError):  # permanence trigger / RESTRICT: the message cannot be deleted
            d._conn().execute("DELETE FROM messages WHERE message_id=?", (m["message_id"],))

    def test_v2_is_idempotent(self):
        self.new_db().close()
        d2 = ChatDB(self.path)
        self.addCleanup(d2.close)
        self.assertEqual(d2.schema_version(), 2)
        rows = d2._conn().execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
        self.assertEqual([r[0] for r in rows], [1, 2])


class TestTransactions(TempDirCase):
    def _deferred_fk_violation(self, d):
        conn = d._conn()
        conn.execute("CREATE TABLE IF NOT EXISTS p_t(id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE IF NOT EXISTS c_t(id INTEGER PRIMARY KEY, pid INTEGER REFERENCES p_t(id) DEFERRABLE INITIALLY DEFERRED)")
        with d.transaction() as c:
            c.execute("INSERT INTO c_t(id,pid) VALUES(1, 999)")  # parent missing; fails only at COMMIT

    def test_failed_commit_rolls_back_and_connection_stays_usable(self):
        d = self.new_db()
        with self.assertRaises(sqlite3.IntegrityError):
            self._deferred_fk_violation(d)
        conn = d._conn()
        self.assertFalse(conn.in_transaction, "failed commit left the connection inside a transaction")
        self.assertEqual(getattr(d._local, "tx_depth", 0), 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM c_t").fetchone()[0], 0)
        cid = d.create_conversation(title="after failure")["conversation_id"]  # next write on the same connection
        d.append_message(cid, "user", "still works")
        self.assertEqual(len(d.get_messages(cid)), 1)

    def test_failed_commit_twice_in_a_row(self):
        d = self.new_db()
        for _ in range(2):
            with self.assertRaises(sqlite3.IntegrityError):
                self._deferred_fk_violation(d)
        d.create_conversation(title="ok")

    def test_exception_rolls_back_everything(self):
        d = self.new_db()
        cid = d.create_conversation(title="t")["conversation_id"]
        with self.assertRaises(RuntimeError):
            with d.transaction():
                d.append_message(cid, "user", "will vanish")
                raise RuntimeError("boom")
        self.assertEqual(d.get_messages(cid), [])
        self.assertFalse(d._conn().in_transaction)

    def test_nested_savepoint_rolls_back_only_inner(self):
        d = self.new_db()
        cid = d.create_conversation(title="t")["conversation_id"]
        with d.transaction():
            d.append_message(cid, "user", "outer kept")
            with self.assertRaises(RuntimeError):
                with d.transaction():
                    d.append_message(cid, "user", "inner dropped")
                    raise RuntimeError("inner")
            d.append_message(cid, "user", "outer again")
        self.assertEqual([m["content"] for m in d.get_messages(cid)], ["outer kept", "outer again"])
        self.assertEqual([m["sequence_number"] for m in d.get_messages(cid)], [1, 2])


class TestConnectionLifecycle(TempDirCase):
    def test_200_short_lived_threads_do_not_accumulate(self):
        d = self.new_db()
        errors = []

        def worker(n):
            try:
                d.list_conversations()
                if n % 2:
                    d.release_connection()  # explicit cleanup path; even threads rely on dead-thread reclamation
            except Exception as exc:  # pragma: no cover
                errors.append(repr(exc))

        for i in range(200):
            t = threading.Thread(target=worker, args=(i,))
            t.start()
            t.join()
        self.assertEqual(errors, [])
        self.assertLessEqual(d.open_connection_count(), 2, "connections accumulated across finished threads")

    def test_200_concurrent_threads_then_all_released(self):
        d = self.new_db()
        barrier = threading.Barrier(50)

        def worker():
            d.list_conversations()
            barrier.wait(timeout=30)
            d.release_connection()

        for _ in range(4):
            ts = [threading.Thread(target=worker) for _ in range(50)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        self.assertLessEqual(d.open_connection_count(), 2)

    def test_release_connection_reopens_transparently(self):
        d = self.new_db()
        d.create_conversation(title="a")
        d.release_connection()
        self.assertEqual(len(d.list_conversations()), 1)

    def test_release_inside_transaction_refused(self):
        d = self.new_db()
        with d.transaction():
            with self.assertRaises(db_module.ChatDBError):
                d.release_connection()

    def test_close_closes_every_connection_and_blocks_reuse(self):
        d = ChatDB(self.path)
        t = threading.Thread(target=d.list_conversations)
        t.start()
        t.join()
        d.close()
        self.assertEqual(d.open_connection_count(), 0)
        with self.assertRaises(db_module.ChatDBError):
            d.list_conversations()


class TestFts(TempDirCase):
    def _seed(self, d):
        cid = d.create_conversation(title="t")["conversation_id"]
        for i in range(5):
            d.append_message(cid, "user", f"searchable needle number {i}")
        return cid

    def test_healthy_index_reports_nothing(self):
        d = self.new_db()
        self._seed(d)
        self.assertEqual(d.fts_integrity(), [])

    def test_emptied_index_is_detected_even_though_integrity_check_passes(self):
        d = self.new_db()
        self._seed(d)
        d._conn().execute("INSERT INTO messages_fts(messages_fts) VALUES('delete-all')")
        self.assertEqual(d.integrity_check(), ["ok"], "plain integrity_check does not see the problem (that was the audit finding)")
        self.assertEqual(len(d.search_messages("needle")), 0)
        self.assertTrue(d.fts_integrity(), "FTS5 rank=1 integrity-check must flag the emptied index")

    def test_rebuild_repairs_and_leaves_messages_untouched(self):
        d = self.new_db()
        cid = self._seed(d)
        before = [(m["message_id"], m["content"], m["sequence_number"]) for m in d.get_messages(cid)]
        d._conn().execute("INSERT INTO messages_fts(messages_fts) VALUES('delete-all')")
        self.assertEqual(d.rebuild_fts()["messages_indexed"], 5)
        self.assertEqual(d.fts_integrity(), [])
        self.assertEqual(len(d.search_messages("needle")), 5)
        self.assertEqual(before, [(m["message_id"], m["content"], m["sequence_number"]) for m in d.get_messages(cid)])

    def test_damaged_index_cannot_pass_backup_verification(self):
        d = self.new_db()
        self._seed(d)
        d._conn().execute("INSERT INTO messages_fts(messages_fts) VALUES('delete-all')")
        bk = self.dir / "bk"
        with self.assertRaises(backup_mod.BackupError):
            backup_mod.create_backup(self.path, bk)
        res = backup_mod.create_backup(self.path, bk, allow_damaged_index=True)  # explicit opt-in only
        v = backup_mod.verify_backup(res.path)
        self.assertFalse(v.ok)
        self.assertTrue(any("messages_fts" in p for p in v.problems), v.problems)

    def test_hostile_search_strings_do_not_raise(self):
        d = self.new_db()
        self._seed(d)
        for q in ['"', "'", "needle OR", "(((", "a AND", "NEAR(", "*", "x:y", "'; DROP TABLE messages;--", ""]:
            d.search_messages(q)
        self.assertEqual(d.stats()["counts"]["messages"], 5)


class TestConsistencyRules(TempDirCase):
    def test_archived_conversation_rejects_every_write_path(self):
        d = self.new_db()
        cid = d.create_conversation(title="t")["conversation_id"]
        d.append_message(cid, "user", "before")
        d.set_archived(cid, True)
        with self.assertRaises(ArchivedConversationError):
            d.append_message(cid, "user", "x")
        with self.assertRaises(ArchivedConversationError):
            d.start_turn(cid, "r1", "x")
        with self.assertRaises(ArchivedConversationError):
            d.create_turn(cid, "r2")
        self.assertEqual(len(d.get_messages(cid)), 1)
        d.set_archived(cid, False)
        d.append_message(cid, "user", "after unarchive")
        self.assertEqual(len(d.get_messages(cid)), 2)

    def test_duplicate_request_same_content_returns_existing_turn(self):
        d = self.new_db()
        cid = d.create_conversation(title="t")["conversation_id"]
        a = d.start_turn(cid, "req-1", "hello")
        b = d.start_turn(cid, "req-1", "hello")
        self.assertTrue(a["created"])
        self.assertFalse(b["created"])
        self.assertEqual(a["turn"]["turn_id"], b["turn"]["turn_id"])
        self.assertEqual(len(d.get_messages(cid)), 2)  # no duplicate user/assistant rows

    def test_duplicate_request_different_content_conflicts(self):
        d = self.new_db()
        cid = d.create_conversation(title="t")["conversation_id"]
        d.start_turn(cid, "req-1", "hello")
        with self.assertRaises(RequestConflictError):
            d.start_turn(cid, "req-1", "something else entirely")
        self.assertEqual(len(d.get_messages(cid)), 2)
        t, created = d.create_turn(cid, "req-2", request_hash="h1")
        self.assertTrue(created)
        self.assertEqual(d.create_turn(cid, "req-2", request_hash="h1")[1], False)
        with self.assertRaises(RequestConflictError):
            d.create_turn(cid, "req-2", request_hash="h2")

    def test_completed_turn_cannot_return_to_streaming_or_change(self):
        d = self.new_db()
        cid = d.create_conversation(title="t")["conversation_id"]
        tid = d.start_turn(cid, "r", "hi")["turn"]["turn_id"]
        d.update_turn(tid, state="complete")
        for new in ("streaming", "failed", "interrupted", "pending"):
            with self.assertRaises(ValueError):
                d.update_turn(tid, state=new)
        with self.assertRaises(ValueError):
            d.update_turn(tid, error="late error")
        t = d.get_turn(tid)
        self.assertEqual(t["state"], "complete")
        self.assertIsNotNone(t["finished_at"])

    def test_interrupted_turn_may_resume_and_clears_finished_at(self):
        d = self.new_db()
        cid = d.create_conversation(title="t")["conversation_id"]
        tid = d.start_turn(cid, "r", "hi")["turn"]["turn_id"]
        d.update_turn(tid, state="interrupted", error="link dropped")
        self.assertIsNotNone(d.get_turn(tid)["finished_at"])
        t = d.update_turn(tid, state="streaming")
        self.assertIsNone(t["finished_at"])
        self.assertIsNone(t["error"])

    def test_complete_message_is_frozen_in_every_column(self):
        d = self.new_db()
        cid = d.create_conversation(title="t")["conversation_id"]
        turn = d.start_turn(cid, "r", "hi")
        mid = turn["assistant_message"]["message_id"]
        d.append_to_message(mid, "answer")
        d.set_message_status(mid, "complete", usage={"total_tokens": 5}, model="m")
        conn = d._conn()
        edits = {
            "content": "'changed'", "reasoning": "'changed'", "role": "'user'", "status": "'streaming'",
            "tool_calls_json": "'[]'", "tool_call_id": "'x'", "tool_name": "'x'", "turn_id": "NULL",
            "metadata": "'{\"a\":1}'", "created_at": "'2000-01-01T00:00:00.000000Z'", "model": "'other'",
            "usage_json": "'{\"total_tokens\":999}'", "sequence_number": "99", "message_id": "'zzz'",
            "conversation_id": "'zzz'",
        }
        for col, val in edits.items():
            with self.assertRaises(sqlite3.DatabaseError, msg=f"column {col} of a complete message was editable"):
                conn.execute(f"UPDATE messages SET {col}={val} WHERE message_id=?", (mid,))
        m = d.get_message(mid)
        self.assertEqual((m["content"], m["model"], m["usage"] if "usage" in m else None), ("answer", "m", m.get("usage")))
        with self.assertRaises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM messages WHERE message_id=?", (mid,))

    def test_interrupted_partial_content_is_preserved_and_permanent(self):
        d = self.new_db()
        cid = d.create_conversation(title="t")["conversation_id"]
        mid = d.start_turn(cid, "r", "hi")["assistant_message"]["message_id"]
        d.append_to_message(mid, "partial ans")
        d.set_message_status(mid, "interrupted")
        self.assertEqual(d.get_message(mid)["content"], "partial ans")
        with self.assertRaises(sqlite3.DatabaseError):
            d._conn().execute("DELETE FROM messages WHERE message_id=?", (mid,))

    def test_last_message_at_tracks_real_activity(self):
        d = self.new_db()
        a = d.create_conversation(title="A")["conversation_id"]
        b = d.create_conversation(title="B")["conversation_id"]
        turn = d.start_turn(a, "r", "hi")
        t0 = d.get_conversation(a)["last_message_at"]
        time.sleep(0.02)
        d.set_message_status(turn["assistant_message"]["message_id"], "complete", usage={"total_tokens": 1})
        t1 = d.get_conversation(a)["last_message_at"]
        self.assertGreater(t1, t0, "assistant completion must advance last_message_at")
        self.assertEqual(d.list_conversations()[0]["conversation_id"], a)
        time.sleep(0.02)
        d.rename_conversation(b, "B renamed")
        d.set_pinned(b, False)
        self.assertEqual(d.get_conversation(a)["last_message_at"], t1)
        self.assertLessEqual(d.get_conversation(b)["last_message_at"], t1, "rename must not count as message activity")
        d.set_archived(a, True)
        d.set_archived(a, False)
        self.assertEqual(d.get_conversation(a)["last_message_at"], t1, "archive/unarchive must not move last_message_at")

    def test_timestamps_strictly_increase_and_ordering_is_deterministic(self):
        stamps = [db_module.utcnow() for _ in range(3000)]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(len(set(stamps)), 3000, "two events must never share a timestamp within one process")
        d = self.new_db()
        ids = [d.create_conversation(title=str(i))["conversation_id"] for i in range(30)]
        self.assertEqual([c["conversation_id"] for c in d.list_conversations()], ids[::-1], "newest first, no ties")
        d.append_message(ids[0], "user", "touch the oldest")
        self.assertEqual(d.list_conversations()[0]["conversation_id"], ids[0])

    def test_invalid_checkpoint_modes_rejected(self):
        d = self.new_db()
        d.create_conversation(title="t")
        for mode in ("PASSIVE", "full", "Restart", "TRUNCATE"):
            self.assertIsInstance(d.checkpoint(mode), list)
        for bad in ("bogus", "", "PASSIVE); DROP TABLE messages;--", None, 3, "PASSIVE;"):
            with self.assertRaises(ValueError):
                d.checkpoint(bad)
        self.assertEqual(d.integrity_check(), ["ok"])

    def test_sequence_numbers_stay_contiguous_under_threads(self):
        d = self.new_db()
        cid = d.create_conversation(title="t")["conversation_id"]
        errors = []

        def worker(n):
            try:
                for i in range(25):
                    if i % 3 == 0:
                        d.start_turn(cid, f"w{n}-{i}", f"u{n}-{i}")
                    else:
                        d.append_message(cid, "user", f"m{n}-{i}")
            except Exception as exc:  # pragma: no cover
                errors.append(repr(exc))
            finally:
                d.release_connection()

        ts = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errors, [])
        seqs = [m["sequence_number"] for m in d.get_messages(cid)]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        self.assertEqual(d.integrity_check(), ["ok"])


if __name__ == "__main__":
    unittest.main()
