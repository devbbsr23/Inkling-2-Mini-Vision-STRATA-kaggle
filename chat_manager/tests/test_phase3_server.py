"""Phase 3 tests: local chat backend against a MOCK gateway. Temp directories only; the live database and STRATA are never touched."""
import http.client
import io
import json
import logging
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import auth as authmod  # noqa: E402
import db as dbmod  # noqa: E402
import server  # noqa: E402
import upstream  # noqa: E402

KEY = "test-key-SECRET-0123456789"
TEST_PW = "correct horse battery staple"      # a throw-away password for temp instances only


def make_auth(directory, password=TEST_PW, **kw):
    """An AuthManager backed by a temp password file (fast scrypt cost, no failed-login delay: tests only)."""
    store = authmod.PasswordStore(Path(directory) / authmod.AUTH_FILE, kdf_n=2 ** 10)
    store.set_password(password)
    kw.setdefault("fail_delay_s", 0)
    return authmod.AuthManager(store, **kw)


class MockGateway:
    """Imitates the web-tool gateway: GET /gateway/health, POST /v1/chat/completions (Bearer key, OpenAI-style answer + 'gateway' trace)."""

    def __init__(self):
        self.mode = "ok"            # ok | http500 | badjson | nochoices | empty | slow | length | reasoning
        self.delay = 0.0
        self.requests = []          # (auth_header_ok, parsed_body)
        self.health_mode = "ok"
        self.uptime = None          # when set, /gateway/health reports it as uptime_s (lets tests simulate a gateway restart)
        self.accept_key = KEY
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj, raw=None):
                b = raw if raw is not None else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path == "/gateway/health":
                    if mock.health_mode == "down":
                        return self._send(503, {})
                    up = {"status": "ok", "model": "mock-model", "max_context": 131072} if mock.health_mode == "ok" else {"status": "error", "error": "engine not ready"}
                    body = {"status": "ok", "version": "mock", "tools": ["fetch_webpage"], "upstream": up}
                    if mock.uptime is not None:
                        body["uptime_s"] = mock.uptime
                    return self._send(200, body)
                self._send(404, {})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                authed = self.headers.get("Authorization") == f"Bearer {mock.accept_key}"
                mock.requests.append((authed, body))
                if not authed:
                    return self._send(401, {"error": {"message": "invalid or missing API key"}})
                if mock.delay:
                    time.sleep(mock.delay)
                m = mock.mode
                if m == "http500":
                    return self._send(502, {"error": {"message": f"upstream STRATA error 500 (key was {mock.accept_key})"}})
                if m == "badjson":
                    return self._send(200, None, raw=b"<html>not json")
                if m == "nochoices":
                    return self._send(200, {"choices": []})
                if m == "empty":
                    return self._send(200, {"choices": [{"message": {"role": "assistant", "content": "  "}, "finish_reason": "stop"}]})
                last = body["messages"][-1]["content"]
                msg = {"role": "assistant", "content": f"echo: {last}"}
                if m == "reasoning":
                    msg["reasoning_content"] = "thinking about it"
                self._send(200, {"id": "x", "model": "mock-model", "choices": [{"index": 0, "message": msg, "finish_reason": "length" if m == "length" else "stop"}],
                                 "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
                                 "gateway": {"rounds": 2, "tool_calls": [{"name": "fetch_webpage", "ok": True, "ms": 12}], "limit_note": None, "seconds": 0.1}})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


class Harness:
    def __init__(self, gateway_port=None, key=KEY, mock=None, keys=None):
        self.td = tempfile.TemporaryDirectory()
        self.dbpath = Path(self.td.name) / "chat.db"
        self.db = dbmod.ChatDB(self.dbpath)
        self.mock = mock or MockGateway()
        self._own_mock = mock is None
        port = gateway_port if gateway_port is not None else self.mock.port
        self.client = upstream.GatewayClient(f"http://127.0.0.1:{port}", keys or upstream.StaticKeyProvider(key), read_timeout=20)
        self.service = server.ChatService(self.db, self.client)
        self.auth = make_auth(self.td.name)
        self.srv = server.make_server(self.service, 0, auth=self.auth)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.cookie = self.csrf = None
        self.login()

    def login(self, password=TEST_PW):
        """Log in like the browser does; later req() calls carry the session cookie and the CSRF token."""
        s, j, hd, _ = self.req("POST", "/api/auth/login", {"password": password}, anon=True)
        if s == 200:
            self.cookie = hd["Set-Cookie"].split(";", 1)[0]
            self.csrf = j["csrf"]
        return s, j, hd

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.service.wait_idle(5)
        if self._own_mock:
            self.mock.stop()
        self.db.close()
        self.td.cleanup()

    def req(self, method, path, body=None, headers=None, raw=None, host=None, anon=False):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        if not anon and self.cookie:
            h["Cookie"] = self.cookie
            if method not in ("GET", "HEAD"):
                h["X-CSRF-Token"] = self.csrf
        data = None
        if raw is not None:
            data = raw
        elif body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        try:
            c.request(method, path, data, h)
            r = c.getresponse()
            b = r.read()
            try:
                j = json.loads(b)
            except ValueError:
                j = None
            return r.status, j, dict(r.getheaders()), b
        finally:
            c.close()

    def new_conv(self, **kw):
        s, j, _, _ = self.req("POST", "/api/conversations", kw)
        assert s == 201, (s, j)
        return j["conversation"]["conversation_id"]

    def send(self, cid, text, rid):
        return self.req("POST", f"/api/conversations/{cid}/messages", {"content": text, "client_request_id": rid})

    def wait_done(self, cid, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            s, j, _, _ = self.req("GET", f"/api/conversations/{cid}/messages")
            if not j["busy"] and all(m["status"] != "streaming" for m in j["messages"]):
                return j
            time.sleep(0.05)
        raise AssertionError("turn did not finish")


class Base(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.log_stream = io.StringIO()
        self.log_handler = logging.StreamHandler(self.log_stream)
        logging.getLogger("chat_manager").addHandler(self.log_handler)
        logging.getLogger("chat_manager").setLevel(logging.DEBUG)

    def tearDown(self):
        logging.getLogger("chat_manager").removeHandler(self.log_handler)
        self.h.close()


class TestStartupAndBinding(unittest.TestCase):
    def test_binds_loopback_only_and_stops_cleanly(self):
        h = Harness()
        try:
            self.assertEqual(h.srv.server_address[0], "127.0.0.1")
            s, j, _, _ = h.req("GET", "/api/status")
            self.assertEqual(s, 200)
            self.assertEqual(j["port"], h.port)
        finally:
            h.close()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", h.port), timeout=1)

    def test_real_port_18100_binding(self):
        probe = socket.socket()
        try:
            probe.bind(("127.0.0.1", server.DEFAULT_PORT))
        except OSError:
            probe.close()
            self.skipTest("port 18100 is in use right now; run this test with the Chat Manager stopped")
        probe.close()
        with tempfile.TemporaryDirectory() as td:
            d = dbmod.ChatDB(Path(td) / "chat.db")
            try:
                srv = server.make_server(server.ChatService(d, upstream.GatewayClient("http://127.0.0.1:1", upstream.StaticKeyProvider(KEY))), server.DEFAULT_PORT, auth=make_auth(td))
                self.assertEqual(srv.server_address, ("127.0.0.1", 18100))
                srv.server_close()
            finally:
                d.close()

    def test_not_reachable_on_other_interfaces(self):
        h = Harness()
        try:
            addrs = {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)} - {"127.0.0.1"}
            for a in addrs:
                with self.assertRaises(OSError):
                    socket.create_connection((a, h.port), timeout=1)
        finally:
            h.close()

    def test_port_can_be_rebound_after_shutdown(self):
        h = Harness()
        port = h.port
        self.assertEqual(h.req("GET", "/api/conversations")[0], 200)
        h.srv.shutdown()
        h.srv.server_close()
        srv2 = server.make_server(h.service, port, auth=h.auth)           # a restart right after stopping must work
        self.assertEqual(srv2.server_address[1], port)
        srv2.server_close()
        h.service.wait_idle(2)
        h.mock.stop()
        h.db.close()
        h.td.cleanup()

    def test_port_in_use_raises(self):
        h = Harness()
        try:
            with self.assertRaises(OSError):
                server.make_server(h.service, h.port, auth=h.auth)
        finally:
            h.close()

    def test_non_loopback_upstream_refused(self):
        with self.assertRaises(ValueError):
            upstream.GatewayClient("http://203.0.113.5:18090", upstream.StaticKeyProvider(KEY))
        with self.assertRaises(ValueError):
            upstream.GatewayClient("https://127.0.0.1:18090", upstream.StaticKeyProvider(KEY))


class TestHttpGuards(Base):
    def test_foreign_host_refused(self):
        s, j, _, _ = self.h.req("GET", "/api/status", host="evil.example:80")
        self.assertEqual(s, 403)
        self.assertEqual(j["error"]["code"], "forbidden_host")

    def test_rebinding_style_host_refused(self):
        s, _, _, _ = self.h.req("GET", "/api/conversations", host=f"attacker.com:{self.h.port}")
        self.assertEqual(s, 403)

    def test_foreign_origin_refused_even_for_get(self):
        s, j, _, _ = self.h.req("GET", "/api/conversations", headers={"Origin": "http://evil.example"})
        self.assertEqual(s, 403)
        self.assertEqual(j["error"]["code"], "forbidden_origin")

    def test_same_origin_allowed(self):
        s, _, _, _ = self.h.req("GET", "/api/conversations", headers={"Origin": f"http://127.0.0.1:{self.h.port}"})
        self.assertEqual(s, 200)

    def test_post_requires_json_content_type(self):
        s, j, _, _ = self.h.req("POST", "/api/conversations", raw=b'{"title":"x"}', headers={"Content-Type": "text/plain"})
        self.assertEqual(s, 415)
        self.assertEqual(self.h.db.list_conversations(), [])

    def test_bad_json_and_non_object(self):
        s, _, _, _ = self.h.req("POST", "/api/conversations", raw=b"{nope", headers={"Content-Type": "application/json"})
        self.assertEqual(s, 400)
        s, _, _, _ = self.h.req("POST", "/api/conversations", raw=b"[1]", headers={"Content-Type": "application/json"})
        self.assertEqual(s, 400)

    def test_oversized_body_refused(self):
        s, _, _, _ = self.h.req("POST", "/api/conversations", raw=b"{}", headers={"Content-Type": "application/json", "Content-Length": str(server.MAX_BODY_BYTES + 1)})
        self.assertEqual(s, 413)

    def test_static_ui_served_with_security_headers(self):
        s, _, hd, b = self.h.req("GET", "/")
        self.assertEqual(s, 200)
        self.assertIn(b"STRATA Chat Manager", b)
        self.assertIn("default-src 'self'", hd["Content-Security-Policy"])
        self.assertEqual(hd["X-Content-Type-Options"], "nosniff")
        for p in ("/static/app.js", "/static/style.css"):
            self.assertEqual(self.h.req("GET", p)[0], 200)
        self.assertEqual(self.h.req("GET", "/static/../server.py")[0], 404)
        self.assertEqual(self.h.req("GET", "/db.py")[0], 404)

    def test_ui_never_uses_innerhtml_or_external_resources(self):
        web = Path(server.WEB_DIR)
        js = (web / "app.js").read_text(encoding="utf-8")
        html = (web / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("eval(", js)
        self.assertNotIn("http://", html.replace("http://www.w3.org", ""))
        self.assertNotIn("https://", html + js)
        for secret_word in ("api_key", "Authorization", "Bearer"):
            self.assertNotIn(secret_word, js + html)

    def test_unknown_endpoint_and_method(self):
        self.assertEqual(self.h.req("GET", "/api/nope")[0], 405)
        self.assertEqual(self.h.req("DELETE", "/api/conversations")[0], 405)


class TestConversations(Base):
    def test_create_list_select_rename(self):
        cid = self.h.new_conv(title="Alpha", system_prompt="You are terse.", settings={"temperature": 0.3})
        s, j, _, _ = self.h.req("GET", f"/api/conversations/{cid}")
        self.assertEqual((s, j["conversation"]["title"], j["conversation"]["system_prompt"]), (200, "Alpha", "You are terse."))
        self.assertEqual(j["conversation"]["settings"], {"temperature": 0.3})
        s, j, _, _ = self.h.req("PATCH", f"/api/conversations/{cid}", {"title": "Beta"})
        self.assertEqual((s, j["conversation"]["title"]), (200, "Beta"))
        s, j, _, _ = self.h.req("GET", "/api/conversations")
        self.assertEqual([c["title"] for c in j["conversations"]], ["Beta"])

    def test_default_title_and_validation(self):
        cid = self.h.new_conv()
        self.assertEqual(self.h.db.get_conversation(cid)["title"], server.DEFAULT_TITLE)
        for bad in ({"title": "x" * 201}, {"system_prompt": 5}, {"settings": {"temperature": 9}}, {"settings": {"evil": 1}}, {"settings": {"max_tokens": True}}, {"settings": []}):
            s, j, _, _ = self.h.req("POST", "/api/conversations", bad)
            self.assertEqual(s, 400, bad)
        self.assertEqual(self.h.req("PATCH", f"/api/conversations/{cid}", {"title": "  "})[0], 400)

    def test_unknown_conversation_404(self):
        self.assertEqual(self.h.req("GET", "/api/conversations/" + "0" * 32)[0], 404)
        self.assertEqual(self.h.req("GET", "/api/conversations/" + "0" * 32 + "/messages")[0], 404)
        self.assertEqual(self.h.send("0" * 32, "hi", "req-00000001")[0], 404)

    def test_listing_orders_by_latest_activity(self):
        a, b = self.h.new_conv(title="A"), self.h.new_conv(title="B")
        self.assertEqual([c["title"] for c in self.h.req("GET", "/api/conversations")[1]["conversations"]], ["B", "A"])
        self.h.send(a, "hello", "req-00000001")
        self.h.wait_done(a)
        self.assertEqual([c["title"] for c in self.h.req("GET", "/api/conversations")[1]["conversations"]], ["A", "B"])

    def test_hostile_ids_do_not_reach_sql(self):
        for cid in ("1'%20OR%201=1", "..%2f..%2fx", "%00"):
            self.assertIn(self.h.req("GET", f"/api/conversations/{cid}")[0], (404, 405))


class TestMessageFlow(Base):
    def test_user_and_assistant_persisted_in_order(self):
        cid = self.h.new_conv(title="T")
        s, j, _, _ = self.h.send(cid, "first question", "req-00000001")
        self.assertEqual((s, j["state"]), (202, "streaming"))
        done = self.h.wait_done(cid)
        self.assertEqual([(m["sequence_number"], m["role"], m["content"], m["status"]) for m in done["messages"]],
                         [(1, "user", "first question", "complete"), (2, "assistant", "echo: first question", "complete")])
        # really in SQLite, through the Phase 2.1 API
        rows = self.h.db.get_messages(cid)
        self.assertEqual([m["content"] for m in rows], ["first question", "echo: first question"])
        self.assertEqual(rows[1]["model"], "mock-model")
        self.assertEqual(rows[1]["usage"]["total_tokens"], 8)
        t = self.h.db.get_turn(rows[0]["turn_id"])
        self.assertEqual(t["state"], "complete")
        self.assertEqual(t["usage"]["gateway"]["tool_calls"][0]["name"], "fetch_webpage")
        self.assertEqual(done["turns"][rows[0]["turn_id"]]["tool_calls"][0]["name"], "fetch_webpage")

    def test_conversation_continuity_context_comes_from_database(self):
        cid = self.h.new_conv(system_prompt="SYS PROMPT")
        self.h.send(cid, "one", "req-00000001")
        self.h.wait_done(cid)
        self.h.send(cid, "two", "req-00000002")
        self.h.wait_done(cid)
        body = self.h.mock.requests[-1][1]
        self.assertEqual([(m["role"], m["content"]) for m in body["messages"]],
                         [("system", "SYS PROMPT"), ("user", "one"), ("assistant", "echo: one"), ("user", "two")])
        self.assertFalse(body["stream"])
        self.assertEqual(body["max_tokens"], server.DEFAULT_MAX_TOKENS)

    def test_new_service_instance_continues_same_conversation(self):
        """Simulates a restart of the Chat Manager and of Kaggle: history comes only from SQLite."""
        cid = self.h.new_conv()
        self.h.send(cid, "before restart", "req-00000001")
        self.h.wait_done(cid)
        svc2 = server.ChatService(self.h.db, self.h.client)
        conv, msgs, _ = svc2.build_context(cid)
        self.assertEqual([m["content"] for m in msgs], ["before restart", "echo: before restart"])

    def test_settings_pass_through_and_unknown_dropped(self):
        cid = self.h.new_conv(settings={"temperature": 0.25, "max_tokens": 100, "reasoning_effort": "none"})
        self.h.send(cid, "x", "req-00000001")
        self.h.wait_done(cid)
        b = self.h.mock.requests[-1][1]
        self.assertEqual((b["temperature"], b["max_tokens"], b["reasoning_effort"]), (0.25, 100, "none"))
        self.assertNotIn("tools", b)

    def test_incomplete_messages_excluded_from_context_but_kept(self):
        cid = self.h.new_conv()
        db = self.h.db
        db.append_message(cid, "user", "kept question")
        db.append_message(cid, "assistant", "PARTIAL TEXT", status="interrupted")
        db.append_message(cid, "assistant", "FAILED TEXT", status="failed")
        db.append_message(cid, "assistant", "STREAMING TEXT", status="streaming")
        db.append_message(cid, "assistant", "good answer")
        self.h.send(cid, "next", "req-00000001")
        end = time.time() + 15
        while time.time() < end and not (self.h.mock.requests and not self.h.service._inflight):
            time.sleep(0.05)
        sent = [m["content"] for m in self.h.mock.requests[-1][1]["messages"]]
        self.assertEqual(sent, ["kept question", "good answer", "next"])
        stored = [m["content"] for m in db.get_messages(cid)]
        for must in ("PARTIAL TEXT", "FAILED TEXT", "STREAMING TEXT"):
            self.assertIn(must, stored)

    def test_reasoning_stored_separately(self):
        self.h.mock.mode = "reasoning"
        cid = self.h.new_conv()
        self.h.send(cid, "q", "req-00000001")
        done = self.h.wait_done(cid)
        a = [m for m in done["messages"] if m["role"] == "assistant"][0]
        self.assertEqual((a["content"], a["reasoning"]), ("echo: q", "thinking about it"))
        self.assertNotIn("thinking", self.h.mock.requests[-1][1]["messages"][-1]["content"])

    def test_length_finish_is_reported(self):
        self.h.mock.mode = "length"
        cid = self.h.new_conv()
        self.h.send(cid, "q", "req-00000001")
        done = self.h.wait_done(cid)
        self.assertEqual(done["turns"][done["messages"][0]["turn_id"]]["finish_reason"], "length")

    def test_auto_title_from_first_message_only(self):
        cid = self.h.new_conv()
        self.h.send(cid, "  What is   the capital of France?  ", "req-00000001")
        self.h.wait_done(cid)
        self.assertEqual(self.h.db.get_conversation(cid)["title"], "What is the capital of France?")
        self.h.send(cid, "another", "req-00000002")
        self.h.wait_done(cid)
        self.assertEqual(self.h.db.get_conversation(cid)["title"], "What is the capital of France?")
        c2 = self.h.new_conv(title="Chosen")
        self.h.send(c2, "zzz", "req-00000003")
        self.h.wait_done(c2)
        self.assertEqual(self.h.db.get_conversation(c2)["title"], "Chosen")

    def test_unicode_and_html_stored_verbatim_and_only_in_json(self):
        cid = self.h.new_conv()
        text = "<script>alert(1)</script> caf\u00e9 \u65e5\u672c\u8a9e \U0001F600 ' OR 1=1 --"
        self.h.send(cid, text, "req-00000001")
        done = self.h.wait_done(cid)
        self.assertEqual(done["messages"][0]["content"], text)
        s, _, hd, b = self.h.req("GET", f"/api/conversations/{cid}/messages")
        self.assertTrue(hd["Content-Type"].startswith("application/json"))

    def test_validation_errors_store_nothing(self):
        cid = self.h.new_conv()
        for content, rid in (("", "req-00000001"), ("   ", "req-00000001"), (5, "req-00000001"), ("ok", "short"), ("ok", "bad id with spaces!!"), ("ok", None)):
            s, _, _, _ = self.h.req("POST", f"/api/conversations/{cid}/messages", {"content": content, "client_request_id": rid})
            self.assertEqual(s, 400, (content, rid))
        self.assertEqual(self.h.db.get_messages(cid), [])
        self.assertEqual(self.h.send(cid, "x" * (server.MAX_CONTENT_CHARS + 1), "req-00000009")[0], 413)
        self.assertEqual(self.h.db.get_messages(cid), [])

    def test_turn_endpoint(self):
        cid = self.h.new_conv()
        _, j, _, _ = self.h.send(cid, "q", "req-00000001")
        self.h.wait_done(cid)
        s, t, _, _ = self.h.req("GET", f"/api/turns/{j['turn_id']}")
        self.assertEqual((s, t["turn"]["state"], len(t["messages"])), (200, "complete", 2))


class TestDuplicatesAndBusy(Base):
    def test_duplicate_submit_runs_model_once(self):
        self.h.mock.delay = 0.4
        cid = self.h.new_conv()
        r1 = self.h.send(cid, "same", "req-00000001")
        r2 = self.h.send(cid, "same", "req-00000001")
        self.assertEqual((r1[0], r2[0]), (202, 202))
        self.assertEqual(r1[1]["turn_id"], r2[1]["turn_id"])
        self.h.wait_done(cid)
        r3 = self.h.send(cid, "same", "req-00000001")       # after completion: idempotent, no new call
        self.assertEqual((r3[0], r3[1]["state"]), (200, "complete"))
        self.assertEqual(len(self.h.mock.requests), 1)
        self.assertEqual(len(self.h.db.get_messages(cid)), 2)

    def test_same_request_id_different_content_conflicts(self):
        cid = self.h.new_conv()
        self.h.send(cid, "original", "req-00000001")
        self.h.wait_done(cid)
        s, j, _, _ = self.h.send(cid, "DIFFERENT", "req-00000001")
        self.assertEqual((s, j["error"]["code"]), (409, "conflict"))
        self.assertEqual(len(self.h.db.get_messages(cid)), 2)

    def test_second_message_while_busy_is_rejected_not_queued(self):
        self.h.mock.delay = 0.6
        cid = self.h.new_conv()
        self.h.send(cid, "first", "req-00000001")
        s, j, _, _ = self.h.send(cid, "second", "req-00000002")
        self.assertEqual((s, j["error"]["code"]), (409, "busy"))
        self.h.wait_done(cid)
        self.assertEqual([m["content"] for m in self.h.db.get_messages(cid) if m["role"] == "user"], ["first"])

    def test_other_conversation_not_blocked(self):
        self.h.mock.delay = 0.4
        a, b = self.h.new_conv(), self.h.new_conv()
        self.assertEqual(self.h.send(a, "a", "req-0000000a")[0], 202)
        self.assertEqual(self.h.send(b, "b", "req-0000000b")[0], 202)
        self.h.wait_done(a)
        self.h.wait_done(b)

    def test_archived_conversation_rejects_messages(self):
        cid = self.h.new_conv()
        self.h.db.set_archived(cid, True)
        s, j, _, _ = self.h.send(cid, "hi", "req-00000001")
        self.assertEqual((s, j["error"]["code"]), (409, "conflict"))
        self.assertEqual(self.h.db.get_messages(cid), [])
        self.assertEqual(self.h.mock.requests, [])


class TestUpstreamFailures(Base):
    def _failed(self, cid, expect_in_error):
        done = self.h.wait_done(cid)
        a = [m for m in done["messages"] if m["role"] == "assistant"][0]
        u = [m for m in done["messages"] if m["role"] == "user"][0]
        self.assertEqual(a["status"], "failed")
        self.assertEqual(u["status"], "complete")                 # the user's message is never lost
        t = done["turns"][a["turn_id"]]
        self.assertEqual(t["state"], "failed")
        self.assertIn(expect_in_error, t["error"])
        self.assertNotIn(KEY, t["error"])
        return done

    def test_gateway_unavailable(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
        s.close()
        h = Harness(gateway_port=dead)
        try:
            cid = h.new_conv()
            self.assertEqual(h.send(cid, "hello", "req-00000001")[0], 202)
            done = h.wait_done(cid)
            a = [m for m in done["messages"] if m["role"] == "assistant"][0]
            self.assertEqual(a["status"], "failed")
            self.assertIn("not reachable", done["turns"][a["turn_id"]]["error"])
            self.assertEqual(h.db.get_messages(cid)[0]["content"], "hello")
            st = h.req("GET", "/api/status")[1]
            self.assertFalse(st["upstream"]["reachable"])
        finally:
            h.close()

    def test_http_error_from_gateway_redacts_key(self):
        self.h.mock.mode = "http500"
        cid = self.h.new_conv()
        self.h.send(cid, "hello", "req-00000001")
        self._failed(cid, "HTTP 502")

    def test_invalid_json_response(self):
        self.h.mock.mode = "badjson"
        cid = self.h.new_conv()
        self.h.send(cid, "hello", "req-00000001")
        self._failed(cid, "invalid response")

    def test_response_without_choices(self):
        self.h.mock.mode = "nochoices"
        cid = self.h.new_conv()
        self.h.send(cid, "hello", "req-00000001")
        self._failed(cid, "invalid response")

    def test_empty_answer_is_a_failure_not_a_blank_message(self):
        self.h.mock.mode = "empty"
        cid = self.h.new_conv()
        self.h.send(cid, "hello", "req-00000001")
        self._failed(cid, "empty answer")

    def test_wrong_key_rejected_after_one_refresh(self):
        self.h.mock.accept_key = "some-other-key"
        cid = self.h.new_conv()
        self.h.send(cid, "hello", "req-00000001")
        self._failed(cid, "rejected the API key")
        self.assertEqual(len(self.h.mock.requests), 2)         # tried, re-read the key once, tried again

    def test_retry_same_request_id_after_failure_reuses_turn(self):
        self.h.mock.mode = "http500"
        cid = self.h.new_conv()
        self.h.send(cid, "retry me", "req-00000001")
        self._failed(cid, "HTTP 502")
        self.h.mock.mode = "ok"
        s, j, _, _ = self.h.send(cid, "retry me", "req-00000001")
        self.assertEqual((s, j["state"]), (202, "streaming"))
        done = self.h.wait_done(cid)
        self.assertEqual([(m["role"], m["status"], m["content"]) for m in done["messages"]],
                         [("user", "complete", "retry me"), ("assistant", "complete", "echo: retry me")])
        self.assertEqual(self.h.db.get_turn(j["turn_id"])["state"], "complete")

    def test_failed_turn_user_message_stays_in_next_context(self):
        self.h.mock.mode = "http500"
        cid = self.h.new_conv()
        self.h.send(cid, "unanswered", "req-00000001")
        self._failed(cid, "HTTP 502")
        self.h.mock.mode = "ok"
        self.h.send(cid, "second", "req-00000002")
        self.h.wait_done(cid)
        self.assertEqual([m["content"] for m in self.h.mock.requests[-1][1]["messages"]], ["unanswered", "second"])

    def test_health_states(self):
        self.h.mock.health_mode = "model_down"
        st = self.h.client.health()
        self.assertTrue(st["reachable"] and not st["model_ready"])
        self.assertIn("engine not ready", st["error"])
        self.h.mock.health_mode = "down"
        self.assertFalse(self.h.client.health()["reachable"])


class TestAtomicCompletionAndRollback(Base):
    def test_failure_during_completion_rolls_back_and_marks_failed(self):
        cid = self.h.new_conv()
        orig = self.h.db.update_turn
        calls = {"n": 0}

        def boom(turn_id, **kw):
            calls["n"] += 1
            if kw.get("state") == "complete":
                raise RuntimeError("simulated crash while completing")
            return orig(turn_id, **kw)

        self.h.db.update_turn = boom
        try:
            self.h.send(cid, "q", "req-00000001")
            done = self.h.wait_done(cid)
        finally:
            self.h.db.update_turn = orig
        a = [m for m in done["messages"] if m["role"] == "assistant"][0]
        self.assertEqual(a["status"], "failed")
        self.assertEqual(a["content"], "")                       # the half-applied answer text was rolled back
        self.assertIn("internal error", done["turns"][a["turn_id"]]["error"])
        self.assertEqual(done["messages"][0]["content"], "q")
        self.assertEqual(self.h.db.integrity_check(), ["ok"])

    def test_db_still_usable_after_worker_failure(self):
        cid = self.h.new_conv()
        orig = self.h.db.set_message_status

        def boom(*a, **kw):
            if a[1] == "complete":
                raise RuntimeError("x")
            return orig(*a, **kw)

        self.h.db.set_message_status = boom
        try:
            self.h.send(cid, "q", "req-00000001")
            self.h.wait_done(cid)
        finally:
            self.h.db.set_message_status = orig
        self.h.send(cid, "q", "req-00000001")                   # retry works
        done = self.h.wait_done(cid)
        self.assertEqual(done["messages"][-1]["status"], "complete")

    def test_stale_streaming_turn_is_marked_interrupted_on_startup(self):
        cid = self.h.new_conv()
        res = self.h.db.start_turn(cid, "req-00000077", "left behind")
        self.assertEqual(self.h.db.mark_interrupted_streams(), {"messages": 1, "turns": 1})
        m = self.h.db.get_message(res["assistant_message"]["message_id"])
        self.assertEqual(m["status"], "interrupted")
        self.h.send(cid, "left behind", "req-00000077")        # retry of the interrupted turn
        done = self.h.wait_done(cid)
        self.assertEqual([x["status"] for x in done["messages"]], ["complete", "complete"])


class TestContextLimits(Base):
    def test_too_long_conversation_is_refused_without_storing_or_truncating(self):
        cid = self.h.new_conv(settings={"max_tokens": 1000})
        big = "word " * 80000                                       # 400k chars ~ 133k tokens (estimate)
        self.h.db.append_message(cid, "user", big)
        self.h.db.append_message(cid, "assistant", "ok")
        before = len(self.h.db.get_messages(cid))
        s, j, _, _ = self.h.send(cid, "one more", "req-00000001")
        self.assertEqual((s, j["error"]["code"]), (413, "context_too_long"))
        self.assertIn("Nothing was sent and nothing was removed", j["error"]["message"])
        self.assertEqual(len(self.h.db.get_messages(cid)), before)
        self.assertEqual(self.h.mock.requests, [])

    def test_long_but_fitting_history_is_sent_whole(self):
        cid = self.h.new_conv()
        for i in range(60):
            self.h.db.append_message(cid, "user", f"q{i} " + "x" * 2000)
            self.h.db.append_message(cid, "assistant", f"a{i}")
        self.h.send(cid, "final", "req-00000001")
        self.h.wait_done(cid)
        self.assertEqual(len(self.h.mock.requests[-1][1]["messages"]), 121)


class TestSearch(Base):
    def test_search_finds_persisted_messages_and_is_injection_safe(self):
        a, b = self.h.new_conv(title="Cats"), self.h.new_conv(title="Dogs")
        self.h.send(a, "tell me about the zeppelin", "req-00000001")
        self.h.wait_done(a)
        self.h.send(b, "something else entirely", "req-00000002")
        self.h.wait_done(b)
        s, j, _, _ = self.h.req("GET", "/api/search?q=zeppelin")
        self.assertEqual(s, 200)
        self.assertTrue(j["results"])
        self.assertTrue(all(r["conversation_id"] == a for r in j["results"]))
        self.assertEqual({r["role"] for r in j["results"]}, {"user", "assistant"})
        for hostile in ('"', "a AND (", "NEAR(", "x*", "'; DROP TABLE messages;--", "\u65e5\u672c\u8a9e"):
            s, j, _, _ = self.h.req("GET", "/api/search?q=" + __import__("urllib.parse").parse.quote(hostile))
            self.assertEqual(s, 200, hostile)
        self.assertEqual(self.h.db.integrity_check(), ["ok"])
        self.assertEqual(self.h.req("GET", "/api/search?q=")[0], 400)
        self.assertEqual(self.h.req("GET", "/api/search")[0], 400)


class TestSecrets(Base):
    def test_key_never_in_responses_logs_or_database(self):
        cid = self.h.new_conv(system_prompt="sp")
        self.h.mock.mode = "http500"                              # this mock error message even echoes the key
        self.h.send(cid, "sensitive-user-text-42", "req-00000001")
        done = self.h.wait_done(cid)
        self.h.mock.mode = "ok"
        self.h.send(cid, "sensitive-user-text-42", "req-00000001")
        self.h.wait_done(cid)
        blobs = [json.dumps(done), self.h.req("GET", "/api/status")[3].decode(), self.h.req("GET", f"/api/conversations/{cid}/messages")[3].decode(),
                 self.log_stream.getvalue(), json.dumps(self.h.db.get_turn(done["messages"][0]["turn_id"]))]
        raw = self.h.dbpath.read_bytes()
        for b in blobs:
            self.assertNotIn(KEY, b)
        self.assertNotIn(KEY.encode(), raw)
        self.assertNotIn("sensitive-user-text-42", self.log_stream.getvalue())      # message content is never logged

    def test_key_provider_repr_hides_key(self):
        self.assertNotIn(KEY, repr(upstream.StaticKeyProvider(KEY)))
        p = upstream.SshKeyProvider("no-such-alias-xyz", timeout=5)
        self.assertNotIn("api_key", repr(p).replace("remote", ""))

    def test_ssh_key_provider_failure_is_clean(self):
        p = upstream.SshKeyProvider("definitely-not-a-host.invalid", timeout=20)
        with self.assertRaises(upstream.UpstreamError) as cm:
            p.get()
        self.assertEqual(cm.exception.kind, "key")


class TestConnectionHygiene(Base):
    def test_handler_and_worker_threads_do_not_leak_connections(self):
        cid = self.h.new_conv()
        for i in range(25):
            self.h.req("GET", "/api/conversations")
            self.h.req("GET", f"/api/conversations/{cid}/messages")
        for i in range(5):
            self.h.send(cid, f"m{i}", f"req-0000000{i}")
            self.h.wait_done(cid)
        time.sleep(0.2)
        self.assertLessEqual(self.h.db.open_connection_count(), 4)


if __name__ == "__main__":
    unittest.main()
