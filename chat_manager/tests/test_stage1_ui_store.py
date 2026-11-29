"""Stage 1 tests: STRATA-UI chat records <-> Windows SQLite (ui_store.py + /api/ui/* routes). Temporary databases only."""
import copy
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import db as dbmod  # noqa: E402
import ui_store  # noqa: E402
from ui_store import UiStore, UiStoreError  # noqa: E402

TOOL_TRACE = [{"round": 1, "name": "fetch_webpage", "args": {"url": "https://example.com/ü"}, "result": "Example Domain ünïcödé", "state": "done", "ms": 12}]


def make_chat(chat_id="chat-1", title="Test_chat"):
    return {"id": chat_id, "title": title, "time": 1_790_000_000_000, "messages": [
        {"role": "user", "text": "Tell me about zeppelins", "time": 1_790_000_000_001, "images": [{"name": "a.png", "url": "data:image/png;base64,AAAA"}], "files": [{"name": "notes.txt", "text": "hello"}]},
        {"role": "assistant", "text": "Zeppelins are airships.", "reasoning": "Think: airships.", "time": 1_790_000_000_002, "thinkSecs": 3, "meta": {"tokens": 21, "tps": 9.5}, "tools": TOOL_TRACE},
        {"role": "user", "text": "multiply 47 by 2", "time": 1_790_000_000_003},
        {"role": "assistant", "text": "94", "time": 1_790_000_000_004},
    ]}


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db = dbmod.ChatDB(Path(self.td.name) / "chat.db")
        self.st = UiStore(self.db)

    def tearDown(self):
        self.db.close()
        self.td.cleanup()

    def rows(self, chat_id="chat-1", rev=1):
        return self.db.get_messages(ui_store.conv_id(chat_id, rev))


class TestSaveLoad(Base):
    def test_new_chat_round_trips_exactly(self):
        chat = make_chat()
        r = self.st.save_chat("chat-1", chat)
        self.assertEqual((r["created"], r["appended"]), (True, 4))
        got = self.st.get_chat("chat-1")["chat"]
        self.assertEqual(got["messages"], chat["messages"])
        self.assertEqual((got["title"], got["time"], got["id"]), ("Test_chat", chat["time"], "chat-1"))

    def test_rows_use_real_columns_and_sequence(self):
        self.st.save_chat("chat-1", make_chat())
        rows = self.rows()
        self.assertEqual([r["sequence_number"] for r in rows], [1, 2, 3, 4])
        self.assertEqual([r["role"] for r in rows], ["user", "assistant", "user", "assistant"])
        self.assertEqual(rows[1]["reasoning"], "Think: airships.")
        self.assertEqual(rows[1]["content"], "Zeppelins are airships.")
        self.assertEqual(rows[1]["metadata"]["strata_ui"]["tools"], TOOL_TRACE)
        self.assertEqual(rows[0]["metadata"]["strata_ui"]["images"][0]["name"], "a.png")
        self.assertTrue(all(r["status"] == "complete" for r in rows))

    def test_status_mapping(self):
        c = make_chat()
        c["messages"] += [{"role": "user", "text": "again", "time": 5}, {"role": "assistant", "text": "partial", "stopped": True, "time": 6},
                          {"role": "user", "text": "more", "time": 7}, {"role": "assistant", "text": "", "error": "HTTP 502", "time": 8}]
        self.st.save_chat("chat-1", c)
        self.assertEqual([r["status"] for r in self.rows()][-4:], ["complete", "interrupted", "complete", "failed"])
        self.assertEqual(self.st.get_chat("chat-1")["chat"]["messages"], c["messages"])

    def test_unicode_and_large_text(self):
        c = make_chat()
        c["messages"][1]["text"] = "ü" * 300_000 + "\U0001F40E"
        self.st.save_chat("chat-1", c)
        self.assertEqual(self.st.get_chat("chat-1")["chat"]["messages"][1]["text"], c["messages"][1]["text"])

    def test_unknown_future_fields_survive(self):
        c = make_chat()
        c["messages"][1]["somethingNew"] = {"a": [1, 2, {"b": None}]}
        c["pinnedByUi"] = True
        self.st.save_chat("chat-1", c)
        got = self.st.get_chat("chat-1")["chat"]
        self.assertEqual(got["messages"][1]["somethingNew"], {"a": [1, 2, {"b": None}]})
        self.assertTrue(got["pinnedByUi"])

    def test_new_database_is_untouched_by_reads(self):
        self.assertEqual(self.st.list_chats()["chats"], [])
        with self.assertRaises(UiStoreError) as cm:
            self.st.get_chat("nope")
        self.assertEqual(cm.exception.status, 404)


class TestDuplicates(Base):
    def test_resaving_the_same_chat_many_times_adds_nothing(self):
        c = make_chat()
        self.st.save_chat("chat-1", c)
        for _ in range(5):
            r = self.st.save_chat("chat-1", copy.deepcopy(c))
            self.assertEqual((r["appended"], r["unchanged"], r["revision_created"]), (0, 4, False))
        self.assertEqual(len(self.rows()), 4)
        self.assertEqual(self.db.stats()["counts"]["conversations"], 1)

    def test_concurrent_saves_of_the_same_chat_do_not_duplicate(self):
        c = make_chat()
        errs = []

        def go():
            try:
                self.st.save_chat("chat-1", copy.deepcopy(c))
            except Exception as e:  # noqa: BLE001
                errs.append(e)
            finally:
                self.db.release_connection()
        ts = [threading.Thread(target=go) for _ in range(12)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errs, [])
        self.assertEqual(len(self.rows()), 4)
        self.assertEqual(self.db.stats()["counts"]["conversations"], 1)

    def test_extension_appends_only_the_new_tail(self):
        c = make_chat()
        self.st.save_chat("chat-1", c)
        c2 = copy.deepcopy(c)
        c2["messages"] += [{"role": "user", "text": "thanks", "time": 9}, {"role": "assistant", "text": "welcome", "time": 10}]
        r = self.st.save_chat("chat-1", c2)
        self.assertEqual((r["appended"], r["unchanged"], r["revision_created"]), (2, 4, False))
        self.assertEqual(len(self.rows()), 6)
        self.assertEqual([m["sequence_number"] for m in self.rows()], [1, 2, 3, 4, 5, 6])

    def test_streaming_pattern_placeholder_then_final(self):
        c = make_chat()
        self.st.save_chat("chat-1", c)
        first = copy.deepcopy(c)
        first["messages"] += [{"role": "user", "text": "q", "time": 9}]
        self.st.save_chat("chat-1", first)
        final = copy.deepcopy(first)
        final["messages"] += [{"role": "assistant", "text": "a", "time": 10}]
        self.st.save_chat("chat-1", final)
        self.assertEqual(len(self.rows()), 6)

    def test_original_rows_never_change_on_resave(self):
        self.st.save_chat("chat-1", make_chat())
        before = [(r["message_id"], r["content"], r["reasoning"], json.dumps(r["metadata"], sort_keys=True), r["created_at"]) for r in self.rows()]
        c = make_chat()
        c["messages"].append({"role": "user", "text": "extra", "time": 1})
        self.st.save_chat("chat-1", c)
        after = [(r["message_id"], r["content"], r["reasoning"], json.dumps(r["metadata"], sort_keys=True), r["created_at"]) for r in self.rows()][:4]
        self.assertEqual(before, after)


class TestRewritesBecomeRevisions(Base):
    def setUp(self):
        super().setUp()
        self.orig = make_chat()
        self.st.save_chat("chat-1", self.orig)
        self.snapshot = [(r["message_id"], r["content"], r["reasoning"], json.dumps(r["metadata"], sort_keys=True), r["status"]) for r in self.rows()]

    def original_intact(self):
        now = [(r["message_id"], r["content"], r["reasoning"], json.dumps(r["metadata"], sort_keys=True), r["status"]) for r in self.rows()]
        self.assertEqual(now, self.snapshot)

    def test_edit_of_a_completed_message_creates_a_revision(self):
        e = copy.deepcopy(self.orig)
        e["messages"][2]["text"] = "multiply 47 by 3"
        e["messages"][3] = {"role": "assistant", "text": "141", "time": 99}
        r = self.st.save_chat("chat-1", e)
        self.assertTrue(r["revision_created"])
        self.assertEqual((r["rev"], r["diverged_at"], r["copied"]), (2, 2, 2))
        self.original_intact()
        self.assertEqual(self.st.get_chat("chat-1")["chat"]["messages"], e["messages"])
        self.assertEqual(len(self.rows(rev=2)), 4)
        revs = self.st.revisions("chat-1")["revisions"]
        self.assertEqual([x["rev"] for x in revs], [1, 2])
        self.assertEqual(revs[1]["supersedes"], ui_store.conv_id("chat-1", 1))
        self.assertEqual(revs[1]["diverged_at"], 2)

    def test_regenerate_last_answer(self):
        e = copy.deepcopy(self.orig)
        e["messages"][3] = {"role": "assistant", "text": "ninety-four", "time": 99}
        r = self.st.save_chat("chat-1", e)
        self.assertTrue(r["revision_created"])
        self.original_intact()
        self.assertEqual(self.st.get_chat("chat-1")["chat"]["messages"][3]["text"], "ninety-four")

    def test_edit_first_message(self):
        e = copy.deepcopy(self.orig)
        e["messages"][0]["text"] = "different"
        r = self.st.save_chat("chat-1", e)
        self.assertEqual((r["rev"], r["copied"], r["appended"]), (2, 0, 4))
        self.original_intact()

    def test_rewind_is_a_hidden_view_and_undo_restores(self):
        short = copy.deepcopy(self.orig)
        short["messages"] = short["messages"][:2]
        r = self.st.save_chat("chat-1", short)
        self.assertEqual((r["revision_created"], r["appended"], r["hidden_after"]), (False, 0, 2))
        self.original_intact()
        self.assertEqual(len(self.rows()), 4)
        self.assertEqual(self.st.get_chat("chat-1")["chat"]["messages"], short["messages"])
        self.assertEqual(self.st.get_chat("chat-1")["info"]["hidden_after"], 2)
        r = self.st.save_chat("chat-1", copy.deepcopy(self.orig))          # Undo
        self.assertEqual((r["revision_created"], r["hidden_after"]), (False, None))
        self.assertEqual(self.st.get_chat("chat-1")["chat"]["messages"], self.orig["messages"])

    def test_rewind_then_continue_makes_a_revision_and_keeps_everything(self):
        short = copy.deepcopy(self.orig)
        short["messages"] = short["messages"][:2] + [{"role": "user", "text": "new direction", "time": 50}, {"role": "assistant", "text": "ok", "time": 51}]
        r = self.st.save_chat("chat-1", short)
        self.assertTrue(r["revision_created"])
        self.original_intact()
        self.assertEqual(len(self.rows()), 4)
        self.assertEqual(len(self.rows(rev=2)), 4)

    def test_second_rewrite_makes_revision_3_and_all_are_kept(self):
        e = copy.deepcopy(self.orig); e["messages"][3]["text"] = "v2"
        self.st.save_chat("chat-1", e)
        e2 = copy.deepcopy(e); e2["messages"][3]["text"] = "v3"
        r = self.st.save_chat("chat-1", e2)
        self.assertEqual(r["rev"], 3)
        self.original_intact()
        self.assertEqual([x["message_count"] for x in self.st.revisions("chat-1")["revisions"]], [4, 4, 4])
        self.assertEqual(self.st.get_chat("chat-1")["chat"]["messages"][3]["text"], "v3")

    def test_resaving_after_a_revision_is_idempotent(self):
        e = copy.deepcopy(self.orig); e["messages"][3]["text"] = "v2"
        self.st.save_chat("chat-1", e)
        for _ in range(3):
            r = self.st.save_chat("chat-1", copy.deepcopy(e))
            self.assertEqual((r["revision_created"], r["appended"]), (False, 0))
        self.assertEqual(len(self.st.revisions("chat-1")["revisions"]), 2)

    def test_database_still_refuses_to_update_or_delete_originals(self):
        mid = self.rows()[0]["message_id"]
        con = sqlite3.connect(str(self.db.path))
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                con.execute("UPDATE messages SET content='x' WHERE message_id=?", (mid,))
            with self.assertRaises(sqlite3.DatabaseError):
                con.execute("DELETE FROM messages WHERE message_id=?", (mid,))
        finally:
            con.close()


class TestRenameSearchArchive(Base):
    def test_rename_persists_and_does_not_touch_messages(self):
        self.st.save_chat("chat-1", make_chat())
        before = [r["message_id"] for r in self.rows()]
        c = make_chat(title="Renamed ünï")
        r = self.st.save_chat("chat-1", c)
        self.assertEqual((r["appended"], r["revision_created"]), (0, False))
        self.assertEqual(self.st.get_chat("chat-1")["chat"]["title"], "Renamed ünï")
        self.assertEqual(self.db.get_conversation(ui_store.conv_id("chat-1", 1))["title"], "Renamed ünï")
        self.assertEqual([r["message_id"] for r in self.rows()], before)

    def test_untitled_chat_created_empty_gets_first_line_title_later_but_a_user_title_is_never_overridden(self):
        empty = {"id": "chat-9", "title": "", "time": 1_790_000_000_000, "messages": []}
        self.st.save_chat("chat-9", empty)
        cid = ui_store.conv_id("chat-9", 1)
        self.assertEqual(self.db.get_conversation(cid)["title"], "New chat")
        full = make_chat("chat-9", title="")
        self.st.save_chat("chat-9", full)
        self.assertEqual(self.db.get_conversation(cid)["title"], "Tell me about zeppelins")
        self.assertEqual(len(self.rows("chat-9")), 4)
        full["title"] = "My own name"; self.st.save_chat("chat-9", full)
        full["title"] = ""; self.st.save_chat("chat-9", full)             # the UI leaving the title blank again must not undo a name already stored in the DB title
        self.assertEqual(self.db.get_conversation(cid)["title"], "My own name")

    def test_rename_after_revision_keeps_the_ui_title_clean(self):
        self.st.save_chat("chat-1", make_chat())
        e = make_chat(); e["messages"][3]["text"] = "edited"
        self.st.save_chat("chat-1", e)
        e["title"] = "Final name"
        self.st.save_chat("chat-1", e)
        self.assertEqual(self.st.get_chat("chat-1")["chat"]["title"], "Final name")
        self.assertEqual(self.st.list_chats()["chats"][0]["title"], "Final name")

    def test_search_text_reasoning_and_unicode(self):
        self.st.save_chat("chat-1", make_chat())
        self.st.save_chat("chat-2", make_chat("chat-2", "Other"))
        h = self.st.search("zeppelins")["results"]
        self.assertEqual({x["chat_id"] for x in h}, {"chat-1", "chat-2"})
        self.assertTrue(self.st.search("airships")["results"])
        self.assertEqual(self.st.search("nonexistentword")["results"], [])
        self.assertEqual(self.st.search("'; DROP TABLE messages; --")["results"], [])
        self.assertEqual(self.db.integrity_check(), ["ok"])

    def test_search_marks_old_revisions(self):
        self.st.save_chat("chat-1", make_chat())
        e = make_chat(); e["messages"][3]["text"] = "uniqueanswerword"
        self.st.save_chat("chat-1", e)
        self.st.save_chat("chat-1", e)
        hits = [x for x in self.st.search("ninety")["results"]]
        self.assertEqual(hits, [])
        hits = self.st.search("uniqueanswerword")["results"]
        self.assertEqual([(h["revision"], h["latest_revision"]) for h in hits], [(2, True)])

    def test_archive_hides_and_undo_restores_with_a_save(self):
        self.st.save_chat("chat-1", make_chat())
        e = make_chat(); e["messages"][3]["text"] = "v2"
        self.st.save_chat("chat-1", e)
        self.assertEqual(self.st.archive("chat-1", True)["revisions"], 2)
        self.assertEqual(self.st.list_chats()["chats"], [])
        self.assertEqual([c["id"] for c in self.st.list_chats(archived=True)["chats"]], ["chat-1"])
        r = self.st.save_chat("chat-1", e)                                  # the UI's Undo saves the chat again
        self.assertTrue(r["unarchived"])
        self.assertEqual([c["id"] for c in self.st.list_chats()["chats"]], ["chat-1"])
        self.assertEqual(self.db.stats()["counts"]["messages"], 8)         # nothing was ever deleted

    def test_list_is_newest_first(self):
        a = make_chat("a", "A"); a["time"] = 1000
        b = make_chat("b", "B"); b["time"] = 3000
        c = make_chat("c", "C"); c["time"] = 2000
        for x in (a, b, c):
            self.st.save_chat(x["id"], x)
        self.assertEqual([x["id"] for x in self.st.list_chats()["chats"]], ["b", "c", "a"])


class TestValidation(Base):
    def bad(self, cid, chat, code=400):
        with self.assertRaises(UiStoreError) as cm:
            self.st.save_chat(cid, chat)
        self.assertEqual(cm.exception.status, code)
        self.assertEqual(self.db.stats()["counts"]["conversations"], 0)

    def test_bad_ids(self):
        for cid in ("", "a/b", "a b", "x" * 65, "ü", "../x", "a;b"):
            self.bad(cid, make_chat())

    def test_bad_shapes(self):
        c = make_chat(); c["id"] = "other"; self.bad("chat-1", c)
        self.bad("chat-1", {"messages": "no"})
        self.bad("chat-1", {"messages": [1]})
        self.bad("chat-1", {"messages": [{"role": "system", "text": "x"}]})
        self.bad("chat-1", {"messages": [{"role": "user", "text": 5}]})
        self.bad("chat-1", {"messages": [], "title": "x" * 400})
        self.bad("chat-1", {"messages": [], "time": "now"})
        self.bad("chat-1", [])

    def test_empty_chat_is_allowed_and_extended_later(self):
        self.st.save_chat("chat-1", {"id": "chat-1", "title": "", "time": 5, "messages": []})
        self.assertEqual(self.st.get_chat("chat-1")["chat"]["messages"], [])
        r = self.st.save_chat("chat-1", make_chat(title=""))
        self.assertEqual(r["appended"], 4)
        self.assertEqual(self.st.get_chat("chat-1")["chat"]["title"], "")

    def test_failed_save_rolls_back_completely(self):
        c = make_chat()
        c["messages"][2] = {"role": "user", "text": "x" * 10, "time": 1, "huge": "y" * (ui_store.MAX_EXTRA_BYTES + 10)}
        self.bad("chat-1", c)


class TestPhase3Interop(Base):
    def test_phase3_conversation_is_visible_and_continuable(self):
        conv = self.db.create_conversation(title="From the old page")
        cid = conv["conversation_id"]
        t = self.db.start_turn(cid, "req-00000001", "hello old", model="m")
        self.db.append_to_message(t["assistant_message"]["message_id"], "hi there")
        self.db.set_message_status(t["assistant_message"]["message_id"], "complete")
        got = self.st.get_chat(cid)["chat"]
        self.assertEqual([(m["role"], m["text"]) for m in got["messages"]], [("user", "hello old"), ("assistant", "hi there")])
        self.assertEqual(got["title"], "From the old page")
        got["messages"] += [{"role": "user", "text": "continue", "time": 1}, {"role": "assistant", "text": "sure", "time": 2}]
        r = self.st.save_chat(cid, got)
        self.assertEqual((r["appended"], r["revision_created"]), (2, False))
        self.assertEqual(len(self.db.get_messages(cid)), 4)
        self.assertEqual(self.st.save_chat(cid, self.st.get_chat(cid)["chat"])["appended"], 0)

    def test_failed_phase3_reply_is_shown_with_its_error(self):
        cid = self.db.create_conversation(title="x")["conversation_id"]
        t = self.db.start_turn(cid, "req-00000002", "q", model="m")
        self.db.update_turn(t["turn"]["turn_id"], state="failed", error="Inference is unavailable")
        self.db.set_message_status(t["assistant_message"]["message_id"], "failed")
        m = self.st.get_chat(cid)["chat"]["messages"][1]
        self.assertEqual(m["error"], "Inference is unavailable")


class TestHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from test_phase3_server import Harness
        cls.h = Harness()

    @classmethod
    def tearDownClass(cls):
        cls.h.close()

    def test_requires_login_and_csrf(self):
        h = self.h
        self.assertEqual(h.req("GET", "/api/ui/chats", anon=True)[0], 401)
        self.assertEqual(h.req("PUT", "/api/ui/chats/c-auth", make_chat("c-auth"), anon=True)[0], 401)
        s, j, _, _ = h.req("PUT", "/api/ui/chats/c-auth", make_chat("c-auth"), headers={"X-CSRF-Token": "wrong"})
        self.assertEqual(s, 403)
        self.assertEqual(h.req("POST", "/api/ui/chats/c-auth/archive", {"archived": True}, headers={"X-CSRF-Token": "wrong"})[0], 403)

    def test_full_cycle_over_http(self):
        h = self.h
        chat = make_chat("c-http", "Test_chat")
        s, j, _, _ = h.req("PUT", "/api/ui/chats/c-http", chat)
        self.assertEqual((s, j["appended"], j["created"]), (200, 4, True))
        s, j, _, _ = h.req("PUT", "/api/ui/chats/c-http", chat)
        self.assertEqual((s, j["appended"]), (200, 0))
        s, j, _, _ = h.req("GET", "/api/ui/chats/c-http")
        self.assertEqual(j["chat"]["messages"], chat["messages"])
        s, j, _, _ = h.req("GET", "/api/ui/chats")
        self.assertIn("c-http", [c["id"] for c in j["chats"]])
        s, j, _, _ = h.req("GET", "/api/ui/search?q=zeppelins")
        self.assertTrue(any(x["chat_id"] == "c-http" for x in j["results"]))
        e = copy.deepcopy(chat); e["messages"][3]["text"] = "edited"
        s, j, _, _ = h.req("PUT", "/api/ui/chats/c-http", e)
        self.assertTrue(j["revision_created"])
        s, j, _, _ = h.req("GET", "/api/ui/chats/c-http/revisions")
        self.assertEqual(len(j["revisions"]), 2)
        s, j, _, _ = h.req("POST", "/api/ui/chats/c-http/archive", {"archived": True})
        self.assertEqual((s, j["archived"]), (200, True))
        s, j, _, _ = h.req("GET", "/api/ui/chats")
        self.assertNotIn("c-http", [c["id"] for c in j["chats"]])
        s, j, _, _ = h.req("GET", "/api/ui/chats?archived=1")
        self.assertIn("c-http", [c["id"] for c in j["chats"]])

    def test_errors(self):
        h = self.h
        self.assertEqual(h.req("GET", "/api/ui/chats/missing-one")[0], 404)
        self.assertEqual(h.req("PUT", "/api/ui/chats/bad%20id", {"messages": []})[0], 405)
        self.assertEqual(h.req("PUT", "/api/ui/chats/c-err", {"messages": "x"})[0], 400)
        self.assertEqual(h.req("PUT", "/api/ui/chats/c-err", raw=b"{nope", headers={"Content-Type": "application/json"})[0], 400)
        self.assertEqual(h.req("PUT", "/api/ui/chats/c-err", raw=b"{}", headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(h.req("GET", "/api/ui/search")[0], 400)
        self.assertEqual(h.req("DELETE", "/api/ui/chats/c-http")[0], 405)        # no hard delete exists
        self.assertEqual(h.req("POST", "/api/ui/chats/c-http/archive", {"archived": "yes"})[0], 400)
        self.assertEqual(h.req("PUT", "/api/ui/chats/x", {"messages": []}, host="evil.example:80")[0], 403)

    def test_larger_than_normal_body_is_accepted_but_hard_limit_holds(self):
        h = self.h
        c = make_chat("c-big")
        c["messages"][0]["images"] = [{"name": "big.png", "url": "data:image/png;base64," + "A" * (5 * 1024 * 1024)}]
        s, j, _, _ = h.req("PUT", "/api/ui/chats/c-big", c)
        self.assertEqual(s, 200)
        s, _, _, _ = h.req("PUT", "/api/ui/chats/c-big", raw=b"{}", headers={"Content-Type": "application/json", "Content-Length": str(40 * 1024 * 1024)})
        self.assertEqual(s, 413)

    def test_phase3_routes_still_work(self):
        h = self.h
        self.assertEqual(h.req("GET", "/api/conversations")[0], 200)
        self.assertEqual(h.req("GET", "/api/status")[0], 200)

    def test_database_integrity_after_all_of_the_above(self):
        self.assertEqual(self.h.db.integrity_check(), ["ok"])
        self.assertEqual(self.h.db.fts_integrity(), [])


if __name__ == "__main__":
    unittest.main()
